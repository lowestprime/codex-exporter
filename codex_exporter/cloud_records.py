"""Reversible Codex Thread -> exporter JSONL conversion.

The unfiltered source copy preserves JSON values, not transport framing or a
machine's rollout. A header stores the Thread without turns, each payload.item
is the original wire item, and each turn footer stores the Turn without items.
The session context deliberately excludes preview and arbitrary thread metadata
so copying it into an excerpt cannot disclose a different turn's content.
"""
from __future__ import annotations

import base64
from collections import Counter
from datetime import timezone
import hashlib
import json
import os
from pathlib import Path
from typing import Any
import uuid

from .timestamps import parse_source_timestamp

FORMAT = 'codex_thread_jsonl_v1'
_ACTIONS = frozenset({
    'commandExecution', 'functionCallOutput', 'fileChange', 'mcpToolCall',
    'dynamicToolCall', 'collabAgentToolCall', 'subAgentActivity', 'webSearch',
    'imageView', 'imageGeneration', 'sleep', 'visibleActivity',
})
_NOTES = frozenset({
    'hookPrompt', 'plan', 'enteredReviewMode', 'exitedReviewMode', 'contextCompaction',
})
_KNOWN = _ACTIONS | _NOTES | {'userMessage', 'agentMessage', 'reasoning'}


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _time(value: Any, *, milliseconds: bool = False) -> str:
    if milliseconds and type(value) in (int, float):
        value = value / 1000
    stamp = parse_source_timestamp(value)
    if stamp is None or stamp.utcoffset() is None:
        return ''
    return stamp.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def _item_time(item: dict, turn: dict, *, first_prompt: bool) -> tuple[str, str]:
    for key in ('startedAtMs', 'completedAtMs', 'timestamp', 'createdAt'):
        stamp = _time(item.get(key), milliseconds=key.endswith('Ms'))
        if stamp:
            return stamp, 'item.' + key
    # Turn start is a useful time for selecting a prompt on older servers.
    # Never assign an answer or action the time of the preceding prompt.
    if first_prompt and item['type'] == 'userMessage':
        stamp = _time(turn.get('startedAt'))
        if stamp:
            return stamp, 'turn.startedAt'
    return '', 'unavailable'


def _id(obj: dict, label: str) -> str:
    value = obj.get('id') if isinstance(obj, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'Cloud {label} must have a nonempty string id.')
    return value


def _summary(thread: dict, provenance: dict) -> dict:
    thread_id = _id(thread, 'thread')
    turns = thread.get('turns')
    if not isinstance(turns, list) or not turns:
        raise ValueError('Cloud thread has no populated turns. Supply history with all turns and items loaded.')
    if (thread.get('nextCursor') is not None or thread.get('hasMore') or thread.get('truncated')
            or (thread.get('turnCount') is not None
                and (type(thread['turnCount']) is not int or thread['turnCount'] != len(turns)))):
        raise ValueError('Cloud thread still has outstanding pages or a mismatched turn count.')
    kinds, states, views, times = Counter(), Counter(), Counter(), Counter()
    seen = set()
    missing_ids = 0
    running_items = 0
    for number, turn in enumerate(turns, 1):
        turn_id = _id(turn, f'turn {number}')
        if turn_id in seen:
            raise ValueError(f'Duplicate cloud turn id at turn {number}. Check pagination.')
        seen.add(turn_id)
        view = turn.get('itemsView')
        if view is not None and view != 'full':
            raise ValueError(f'Cloud turn {number} has a partial itemsView. Load all items before export.')
        views[view or 'unspecified'] += 1
        states[str(turn.get('status') or 'unspecified')] += 1
        if not isinstance(turn.get('items'), list):
            raise ValueError(f'Cloud turn {number} has no items array.')
        if (turn.get('itemsNextCursor') is not None or turn.get('hasMoreItems') or turn.get('itemsTruncated')
                or (turn.get('itemCount') is not None
                    and (type(turn['itemCount']) is not int or turn['itemCount'] != len(turn['items'])))):
            raise ValueError(f'Cloud turn {number} still has outstanding items or an inconsistent item count.')
        first_prompt = True
        item_ids = set()
        for position, item in enumerate(turn['items'], 1):
            kind = item.get('type') if isinstance(item, dict) else None
            if not isinstance(kind, str) or not kind.strip():
                raise ValueError(f'Cloud turn {number}, item {position} has no type.')
            if item.get('id') is not None:
                item_id = _id(item, f'turn {number}, item {position}')
                if item_id in item_ids:
                    raise ValueError(f'Duplicate cloud item id in turn {number}. Check pagination.')
                item_ids.add(item_id)
            if item.get('outputDeferred'):
                raise ValueError(f'Cloud turn {number}, item {position} still has deferred output.')
            kinds[kind] += 1
            running_items += int(item.get('status') == 'inProgress')
            missing_ids += int(not item.get('id'))
            times[_item_time(item, turn, first_prompt=first_prompt)[1]] += 1
            if kind == 'userMessage':
                first_prompt = False
    if not kinds:
        raise ValueError('Cloud thread has no items. A metadata listing cannot be exported as a transcript.')
    state = thread.get('status')
    active = (state.get('type') if isinstance(state, dict) else state) == 'active'
    title = thread.get('name') or thread.get('title')
    # Acquisition code is responsible for provenance (never credentials, full
    # transport URLs, raw pages or response bodies). Descriptive fields here
    # concern only the supplied projection, even when every page was consumed.
    return {
        **provenance,
        'format': FORMAT, 'thread_id': thread_id,
        'title': title.strip() if isinstance(title, str) else '',
        'turn_count': len(turns), 'item_count': sum(kinds.values()),
        'item_types': dict(kinds), 'unknown_item_types': {
            key: count for key, count in kinds.items() if key not in _KNOWN
        },
        'turn_status_counts': dict(states), 'turn_items_view_counts': dict(views),
        'items_without_id': missing_ids, 'item_timestamp_sources': dict(times),
        'in_progress': bool(active or states['inProgress'] or running_items or provenance.get('active')),
        'history_scope': provenance.get('history_scope') or provenance.get('scope') or 'provided_thread',
        'normalization': 'Reversible JSON values for the supplied Thread in the full JSONL only. '
                         'No server rollout, transport bytes or unreturned history are inferred.',
        'referenced_files_downloaded': False,
    }


def _rows(thread: dict, info: dict):
    context = {key: val for key, val in info.items() if key not in ('title', 'preview')}
    yield {'type': 'session_meta', 'payload': {'id': thread['id'], 'cloud_source': context}}
    yield {'type': 'world_state', 'cloud_record': {
        'kind': 'thread', 'data': {key: val for key, val in thread.items() if key != 'turns'}}}
    for n, turn in enumerate(thread['turns']):
        first_prompt = True
        for i, item in enumerate(turn['items']):
            # item_completed is only the compatibility envelope. The item's own
            # status is authoritative, including an in-progress or failed state.
            payload = {'type': 'item_completed', 'turn_id': turn['id'], 'item': item}
            if item.get('clientId'):
                payload['client_id'] = item['clientId']
            stamp, source = _item_time(item, turn, first_prompt=first_prompt)
            if item['type'] == 'userMessage':
                first_prompt = False
            row = {'type': 'event_msg', 'payload': payload, 'cloud_record': {
                'kind': 'item', 'turn': n, 'index': i, 'timestamp_source': source}}
            if stamp:
                row['timestamp'] = stamp
            yield row
        # A footer prevents the *next* turn's error or metadata being swept
        # into the preceding turn by inclusive human-anchor range selection.
        footer = {'type': 'world_state', 'cloud_record': {
            'kind': 'turn', 'turn': n, 'item_count': len(turn['items']),
            'data': {key: val for key, val in turn.items() if key != 'items'}}}
        status, error = turn.get('status'), turn.get('error')
        if status in ('failed', 'interrupted') or error:
            footer['type'] = 'event_msg'
            footer['payload'] = {'type': 'error' if error else 'turn_aborted', 'turn_id': turn['id']}
            stamp = _time(turn.get('completedAt'))
            if stamp:
                footer['timestamp'] = stamp
        yield footer


def write_thread(thread: dict, output: Path, *, provenance: dict) -> dict:
    """Write a fresh normalized source, refusing a partial view or empty listing."""
    info = _summary(thread, provenance)
    output = Path(output)
    # Only remove files owned by this invocation. An existing rollout is never
    # a suitable target, even if conversion fails part of the way through.
    stream = open(output, 'xb', opener=lambda path, flags: os.open(path, flags, 0o600))
    try:
        with stream:
            for row in _rows(thread, info):
                stream.write((_json(row) + '\n').encode('utf-8'))
    except BaseException:
        output.unlink(missing_ok=True)
        raise
    return info


def restore_thread(source: Path) -> dict:
    """Recover the JSON Thread value from an unabridged normalized source copy.

    A selected excerpt has no full thread header and cannot be mistaken for an
    entire thread. Verify archive/source digests separately for byte integrity.
    """
    bad = 'Expected a complete, ordered Codex cloud source. A selected excerpt cannot restore a whole thread.'
    with Path(source).open('r', encoding='utf-8') as stream:
        try:
            rows = (json.loads(line) for line in stream)
            context = next(rows)['payload']['cloud_source']
            header = next(rows)['cloud_record']
            if context['format'] != FORMAT or header['kind'] != 'thread':
                raise ValueError(bad)
            thread = header['data']
            if thread['id'] != context['thread_id'] or 'turns' in thread:
                raise ValueError(bad)
            turns, items = [], []
            count = 0
            for row in rows:
                meta = row['cloud_record']
                if meta['turn'] != len(turns):
                    raise ValueError(bad)
                if meta['kind'] == 'item' and meta['index'] == len(items):
                    items.append(row['payload']['item'])
                    count += 1
                elif meta['kind'] == 'turn' and meta['item_count'] == len(items):
                    turns.append({**meta['data'], 'items': items})
                    items = []
                else:
                    raise ValueError(bad)
            if items or len(turns) != context['turn_count'] or count != context['item_count']:
                raise ValueError(bad)
            return {**thread, 'turns': turns}
        except (KeyError, TypeError, StopIteration) as exc:
            raise ValueError(bad) from exc


def _shared_digest(value: dict) -> str:
    """Stable across indentation and key order, including on large shares."""
    digest = hashlib.sha256()
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':'))
    for chunk in encoder.iterencode(value):
        digest.update(chunk.encode('utf-8'))
    return digest.hexdigest()


def _shared_projection(raw: bytes) -> tuple[dict, dict]:
    """Project only the supported saved v1 shape. This is not a network API."""
    from .cloud_sources import _ID, _invalid_number, _strict_pairs
    try:
        thread = json.loads(raw.decode('utf-8-sig'), object_pairs_hook=_strict_pairs,
                            parse_constant=_invalid_number)
        # Reject overflowed numbers and unpaired surrogates before publication.
        seed = _shared_digest(thread)
    except (ValueError, RecursionError):
        raise ValueError('Expected UTF-8 shared JSON with unique keys and finite JSON values.') from None
    if not isinstance(thread, dict) or type(thread.get('version')) is not int or thread['version'] != 1:
        raise ValueError('Unsupported shared JSON version. Only the version 1 projection is supported.')
    if not isinstance(thread.get('title'), str) or not thread['title'].strip():
        raise ValueError('Shared JSON requires a nonempty title.')
    turns = thread.get('turns')
    if (not isinstance(turns, list) or not turns or thread.get('error')
            or any(k in thread for k in ('result', 'thread', 'shared_json_base64'))):
        raise ValueError('Expected one shared JSON object with a nonempty turns array.')

    synthetic = Counter()

    def prepare(obj, kind, index):
        if not isinstance(obj, dict):
            raise ValueError(f'Expected a shared {kind} object.')
        # Do not silently treat an incomplete page or unloaded view as the
        # entire supplied projection. Output truncation inside text is kept.
        for key, value in obj.items():
            flag = key.replace('_', '').lower()
            if ((flag in ('hasmore', 'hasmoreturns', 'hasmoreitems', 'partial', 'ispartial',
                          'truncated', 'turnstruncated', 'itemstruncated', 'outputdeferred')
                 and value is not None and value is not False)
                    or (flag in ('nextcursor', 'itemsnextcursor', 'turnsnextcursor') and value is not None)
                    or (flag in ('turnsview', 'itemsview') and value not in (None, 'full'))):
                raise ValueError(f'Shared {kind} contains partial or deferred data.')
            if (kind, flag) in (('thread', 'turncount'), ('turn', 'itemcount')):
                loaded = obj.get('turns' if kind == 'thread' else 'items')
                if type(value) is not int or not isinstance(loaded, list) or value != len(loaded):
                    raise ValueError(f'Shared {kind} has a mismatched count.')
        keys = ('id', kind + 'Id', kind + '_id')
        ids = [obj[k] for k in keys if k in obj]
        if not ids:
            synthetic[kind] += 1
            obj['id'] = str(uuid.uuid5(uuid.NAMESPACE_URL, f'urn:codex:shared:v1:{seed}:{kind}:{index}'))
        else:
            if (any(not isinstance(i, str) or not i.strip() or i.strip() != i or not i.isprintable()
                    for i in ids) or len(set(ids)) != 1):
                raise ValueError(f'Invalid or conflicting shared {kind} identifiers.')
            obj['id'] = ids[0]

    prepare(thread, 'thread', 'root')
    if not _ID.fullmatch(thread['id']):
        raise ValueError('Invalid shared thread ID.')
    thread['name'] = thread['title']
    for n, turn in enumerate(turns):
        prepare(turn, 'turn', n)
        items = turn.get('items')
        if not isinstance(items, list) or not items:
            raise ValueError('Every shared turn requires a nonempty array of typed items.')
        recognized = False
        for i, item in enumerate(items):
            prepare(item, 'item', f'{n}/{i}')
            kind = item.get('type')
            if not isinstance(kind, str) or not kind.strip() or not kind.isprintable():
                raise ValueError('Every shared item requires a type.')
            if kind in ('userMessage', 'agentMessage'):
                _validate_shared_message(item)
            elif kind in _ACTIONS and not any(
                    k not in ('id', 'itemId', 'item_id', 'type', 'startedAtMs', 'completedAtMs', 'timestamp')
                    and v is not None and v != '' for k, v in item.items()):
                raise ValueError('Shared action has no supplied details.')
            if kind in _KNOWN and kind not in ('reasoning', 'contextCompaction'):
                recognized = True
        if not recognized:
            raise ValueError('Each shared turn needs a recognized visible item. Unsupported turn shape.')

    details = {
        'scope': 'shared_projection', 'history_scope': 'shared_projection',
        'capture': 'saved_shared_json', 'shared_version': 1,
        'input_sha256': hashlib.sha256(raw).hexdigest(), 'input_bytes': len(raw),
        'complete': False, 'server_completeness_verified': False,
        'synthetic_thread_id': bool(synthetic['thread']),
        'synthetic_turn_count': synthetic['turn'], 'synthetic_item_count': synthetic['item'],
        'saved_input': 'Exact supplied bytes recoverable only from the full normalized source copy.',
    }
    _summary(thread, details)
    # Keep the raw input out of session metadata, manifests and bounded
    # selections. Base64 prevents source marker scans from counting it twice.
    thread['shared_json_base64'] = base64.b64encode(raw).decode('ascii')
    return thread, details


def _validate_shared_message(item: dict) -> None:
    bodies = [item[k] for k in ('content', 'text', 'message') if item.get(k) is not None]
    if len(bodies) != 1:
        raise ValueError('Each shared message requires one unambiguous body.')
    parts = bodies[0] if isinstance(bodies[0], list) else bodies
    visible = False
    for part in parts:
        if isinstance(part, str):
            visible |= bool(part.strip())
        elif isinstance(part, dict) and isinstance(part.get('type'), str) and part['type'].strip():
            if part['type'] in ('text', 'inputText', 'input_text', 'output_text'):
                if not isinstance(part.get('text'), str):
                    raise ValueError('Invalid shared text part.')
                visible |= bool(part['text'].strip())
            elif part['type'] in ('image', 'localImage', 'audio', 'localAudio', 'inputImage',
                                   'inputAudio', 'input_image', 'input_audio', 'skill', 'mention',
                                   'file', 'attachment'):
                visible = True
            else:
                raise ValueError('Unsupported shared message content type.')
        else:
            raise ValueError('Invalid shared message content.')
    if not visible:
        raise ValueError('Shared message has no visible body.')


def read_shared_json(path: Path) -> tuple[dict, dict]:
    """Import an explicitly selected, offline version 1 shared projection."""
    return _shared_projection(Path(path).read_bytes())


def restore_shared_json(source: Path) -> bytes:
    """Recover exact UTF-8 input bytes, including absent IDs, BOM and whitespace.

    The SHA-256 check detects inconsistency, not authenticity. Verify the
    normalized archive or its trusted digest separately.
    """
    thread = restore_thread(source)
    with Path(source).open('r', encoding='utf-8') as stream:
        info = json.loads(stream.readline())['payload']['cloud_source']
    if info.get('capture') != 'saved_shared_json' or not isinstance(thread.get('shared_json_base64'), str):
        raise ValueError('Expected a full saved shared JSON source.')
    try:
        raw = base64.b64decode(thread['shared_json_base64'], validate=True)
    except ValueError:
        raise ValueError('Invalid saved shared JSON encoding.') from None
    if (hashlib.sha256(raw).hexdigest() != info.get('input_sha256')
            or len(raw) != info.get('input_bytes')
            or _shared_digest(_shared_projection(raw)[0]) != _shared_digest(thread)):
        raise ValueError('Saved shared JSON does not match the normalized source or digest.')
    return raw


def _part_text(part: Any) -> str:
    """Show literal text and attachment references without dereferencing them."""
    if isinstance(part, str):
        return part
    if not isinstance(part, dict):
        return _json(part)
    kind = str(part.get('type', ''))
    if kind in ('text', 'inputText', 'input_text', 'output_text') and isinstance(part.get('text'), str):
        return part['text']
    if kind == 'encrypted_content':
        return '[Encrypted content retained in the source copy]'
    if kind in ('image', 'localImage', 'audio', 'localAudio', 'inputImage', 'inputAudio',
                'input_image', 'input_audio', 'skill', 'mention', 'file', 'attachment'):
        refs = [str(part[key]) for key in ('name', 'path', 'fileId', 'file_id',
                'url', 'imageUrl', 'audioUrl', 'image_url', 'audio_url') if part.get(key)]
        refs = ['embedded data in source copy' if ref.lower().startswith('data:') else ref for ref in refs]
        return f'[{kind}: {" ".join(refs) or "reference in source copy"}]'
    return _json(part)


def _parts(value: Any) -> str:
    if value is None:
        return ''
    if isinstance(value, list):
        return '\n'.join(_part_text(part) for part in value)
    return _part_text(value)


def _action(item: dict) -> tuple[str, str]:
    """Keep invocation data apart from result data for --tool-outputs."""
    kind = item['type']
    if kind == 'functionCallOutput':
        return f"Function output · {item.get('name') or 'unnamed'}", _parts(item.get('output'))
    if kind == 'visibleActivity':
        return 'Visible activity', _parts(item.get('text'))
    if kind == 'fileChange':
        changes = item.get('changes')
        if not isinstance(changes, list):
            return 'File change', _parts(changes)
        body = []
        for change in changes:
            if isinstance(change, dict):
                body.append(_json({k: v for k, v in change.items() if k != 'diff'}))
                if change.get('diff'):
                    body.append(str(change['diff']))
            else:
                body.append(_json(change))
        return 'File change', '\n'.join(body)
    if kind == 'imageGeneration':
        # The result alternative holds base64 image data. Keep exact bytes in
        # the source copy and human-readable references in the Markdown.
        visible = {k: v for k, v in item.items() if k not in ('result', 'type', 'status') and v is not None}
        if item.get('result'):
            visible['embeddedImage'] = 'Retained in source copy'
        return 'Image generation', _json(visible)
    fields = {
        'mcpToolCall': ('MCP tool', ('server', 'tool', 'arguments'), ('result', 'error')),
        'dynamicToolCall': ('Dynamic tool', ('namespace', 'tool', 'arguments'), ('contentItems', 'success', 'error')),
        'collabAgentToolCall': ('Agent collaboration', ('tool', 'senderThreadId', 'receiverThreadIds', 'prompt'),
                                ('agentsStates', 'error')),
        'webSearch': ('Web search', ('query', 'action'), ('results',)),
        'subAgentActivity': ('Subagent activity', ('kind', 'agentThreadId', 'agentPath'), ()),
        'sleep': ('Sleep', ('durationMs',), ()),
        'imageView': ('Image viewed', ('path',), ()),
    }
    label, args, results = fields[kind]
    parameters = {k: item[k] for k in args if item.get(k) is not None}
    if parameters:
        label += '\n' + _json(parameters)
    body = []
    for key in results:
        if item.get(key) is not None:
            value = item[key]
            if key == 'contentItems':
                value = _parts(value)
            body.append(f'{key}: ' + (value if isinstance(value, str) else _json(value)))
    return label, '\n'.join(body)


def _payload_item(obj: dict) -> dict:
    payload = obj.get('payload')
    value = payload.get('item') if isinstance(payload, dict) else None
    return value if isinstance(value, dict) else {}


def cloud_ignored_reason(obj: dict, *, include_actions: bool, include_reasoning_summaries: bool) -> str:
    if obj.get('cloud_record', {}).get('kind') == 'turn':
        return 'metadata_only'
    kind = _payload_item(obj).get('type')
    if not isinstance(kind, str) or kind not in _KNOWN:
        return 'unrecognized_schema'
    if kind == 'reasoning':
        return 'reasoning_summary_empty' if include_reasoning_summaries else 'reasoning_summary_opt_in_disabled'
    if not include_actions and kind in _ACTIONS:
        return 'action_rendering_disabled'
    return 'empty_cloud_item'


def classify_cloud_item(obj: dict, *, seq: int, timestamp: str, include_actions: bool,
                        include_reasoning_summaries: bool, tool_outputs: str, max_tool_chars: int,
                        strip: bool, max_line_chars: int, max_repeated_lines: int, cli_module=None):
    """Render known protocol items without copying tool bodies into other views."""
    if cli_module is None:
        from . import cli
    else:
        cli = cli_module

    def clean(value: str) -> str:
        return cli.process_source_truncation_markers(cli.strip_hogs(
            value, enabled=strip, max_line_chars=max_line_chars,
            max_repeated_lines=max_repeated_lines)).strip()

    if obj.get('cloud_record', {}).get('kind') == 'turn':
        turn = obj['cloud_record'].get('data')
        if not isinstance(turn, dict):
            return None
        status, error = turn.get('status'), turn.get('error')
        if status not in ('failed', 'interrupted') and not error:
            return None
        note = 'Recorded turn status: ' + str(status or 'unspecified')
        if error:
            note += '\n\n' + cli.fenced_block(_json(error), 'json')
        return cli.Record('note', 'system', clean(note), timestamp, 'cloud_turn_status', seq)

    item = _payload_item(obj)
    kind = item.get('type')
    if not isinstance(kind, str) or kind not in _KNOWN:
        return None  # Existing audit, strict-event and unknown-sidecar policies.

    if kind in ('userMessage', 'agentMessage'):
        role = 'user' if kind == 'userMessage' else 'assistant'
        body = _parts(item.get('content') if role == 'user' else item.get('text'))
        if not body:
            body = _parts(item.get('text') or item.get('message') or item.get('content'))
        if role == 'assistant' and item.get('questions'):
            body += '\n\nQuestions\n' + _json(item['questions'])
        body = clean(body)
        return cli.Record('message', role, body, timestamp, kind, seq) if body else None

    if kind == 'reasoning':
        if not include_reasoning_summaries:
            return None
        summary = clean(_parts(item.get('summary')))
        if not summary:
            return None
        return cli.Record('note', 'assistant', 'Reasoning summary (opt-in)\n\n' + summary,
                          timestamp, 'reasoning_summary', seq)

    if kind in _NOTES:
        if kind == 'hookPrompt':
            text = 'Hook prompt\n\n' + _json(item.get('fragments'))
        elif kind == 'plan':
            text = 'Plan\n\n' + _parts(item.get('text'))
        elif kind == 'contextCompaction':
            text = 'Recorded context compaction'
        else:
            text = ('Entered review mode' if kind == 'enteredReviewMode' else 'Exited review mode')
            text += '\n\n' + _parts(item.get('review'))
        return cli.Record('note', 'assistant' if kind == 'plan' else 'system', clean(text), timestamp, kind, seq)

    if not include_actions:
        return None
    if kind == 'commandExecution':
        # Keep the established command renderer, including exit/status,
        # literal aggregate, tail/summary limits and adaptive code fences.
        result = cli.extract_action_record(item, timestamp=timestamp, source_type=kind, seq=seq,
            strip=strip, max_line_chars=max_line_chars, max_repeated_lines=max_repeated_lines,
            tool_outputs=tool_outputs, max_tool_chars=max_tool_chars)
        if result is not None:
            return result
        return cli.Record('action', 'tool', 'Command execution', timestamp, kind, seq)

    label, output = _action(item)
    text = [clean(label)]
    body = cli.summarize_tool_output(clean(output), tool_outputs, max_tool_chars)
    if body:
        text.append(cli.fenced_block(body, 'diff' if kind == 'fileChange' else 'text'))
    text.extend(cli.tool_completion_lines(cli.tool_output_metadata(item)))
    return cli.Record('action', 'tool', '\n\n'.join(text), timestamp, kind, seq)
