"""Cloud projections retain exact JSON values and use existing selection policies."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import zipfile

import pytest

from codex_exporter import cli
from codex_exporter.cloud_records import restore_thread, write_thread
from codex_exporter.selection import excerpt_turns, index_turns, resolve_since
from codex_exporter.snapshot import snapshot_source


SID = '00000000-1111-4222-8333-444444444444'
PROVENANCE = {'scope': 'provided_thread', 'complete': False}
OPTIONS = dict(include_actions=True, tool_outputs='full', max_tool_chars=100,
               strip=False, max_line_chars=20_000, max_repeated_lines=25)


@pytest.fixture
def thread():
    return {'id': SID, 'name': 'Synthetic conversation', 'preview': 'Earlier hidden prompt',
            'sessionId': 'different-session-tree', 'createdAt': 100, 'updatedAt': 300,
            'futureField': {'preserved': True}, 'turns': [
        {'id': 'turn-A', 'status': 'completed', 'itemsView': 'full', 'startedAt': 0, 'items': [
            {'type': 'userMessage', 'id': 'msg-A', 'clientId': 'client-A', 'content': [
                {'type': 'text', 'text': 'Earlier hidden prompt'}]},
            {'type': 'agentMessage', 'id': 'agent-A', 'text': 'Earlier hidden reply'},
        ]},
        {'id': 'turn-B', 'status': 'failed', 'startedAt': 100, 'completedAt': 300,
         'error': {'message': 'Failure detail B'}, 'itemsView': 'full', 'items': [
            {'type': 'userMessage', 'id': 'msg-B', 'startedAtMs': 101345, 'content': [
                {'type': 'text', 'text': 'Select this 🧠'}, {'type': 'text', 'text': 'Select this 🧠'},
                {'type': 'image', 'fileId': 'file-reference'}, {'type': 'localAudio', 'path': 'audio.wav'},
                {'type': 'image', 'url': 'data:image/png;base64,AAAB'}, {'type': 'skill', 'name': 'Document', 'path': 'skill.md'}]},
            {'type': 'reasoning', 'id': 'summary-B', 'summary': ['Explicit summary'], 'content': ['private-content']},
            {'type': 'commandExecution', 'id': 'cmd-B', 'command': 'echo cmd-B', 'startedAtMs': 145032,
             'aggregatedOutput': '{"message":"literal-output"}', 'exitCode': 4, 'status': 'failed'},
            {'type': 'agentMessage', 'id': 'agent-B', 'text': 'Last reply', 'questions': [
                {'title': 'Select a color', 'options': ['Blue', 'Red']}], 'completedAtMs': 255555},
        ]},
    ]}


@pytest.fixture
def normalized(thread, tmp_path):
    path = tmp_path / f'cloud-{SID}.jsonl'
    write_thread(thread, path, provenance=PROVENANCE)
    return path


def test_wire_roundtrip_preserves_json_without_repeating_item_bodies(thread, tmp_path):
    original = copy.deepcopy(thread)
    path = tmp_path / 'normalized.jsonl'
    info = write_thread(thread, path, provenance=PROVENANCE)
    assert info['item_count'] == 6 and info['turn_count'] == 2
    assert info['turn_status_counts'] == {'completed': 1, 'failed': 1}
    assert info['turn_items_view_counts'] == {'full': 2}
    assert info['item_timestamp_sources'] == {
        'turn.startedAt': 1, 'item.startedAtMs': 2, 'item.completedAtMs': 1, 'unavailable': 2,
    }
    assert info['complete'] is False and info['referenced_files_downloaded'] is False
    assert restore_thread(path) == original == thread
    assert path.read_bytes().count(b'literal-output') == 1
    assert path.read_bytes().count(b'Failure detail B') == 1
    if os.name != 'nt':
        assert path.stat().st_mode & 0o077 == 0


def test_media_client_id_turn_time_and_excerpts_are_isolated(normalized):
    with snapshot_source(normalized) as snapshot:
        idx = index_turns(snapshot)
        assert len(idx.turns) == 2
        assert idx.turns[0].timestamp == '1970-01-01T00:00:00Z'
        assert idx.turns[1].timestamp == '1970-01-01T00:01:41.345000Z'
        assert 'client-A' in idx.turns[0].item_ids
        for selector in ('text:Select this 🧠', 'id:turn-B', 'time:1970-01-01T00:01:41Z'):
            assert resolve_since(idx, selector).number == 2
        first = excerpt_turns(snapshot, 1, 1, index=idx)
        second = excerpt_turns(snapshot, 2, 2, index=idx)
        assert b'Failure detail B' not in first.path.read_bytes()
        assert b'Earlier hidden' not in second.path.read_bytes()
        assert b'file-reference' in second.path.read_bytes()
        with pytest.raises(ValueError, match='excerpt'):
            restore_thread(second.path)


def test_records_role_scope_timing_and_completion(normalized):
    records, meta = cli.parse_session(normalized, **OPTIONS)
    assert not meta['_unknown_event_types']
    assert [r.role for r in records if r.kind == 'message'] == ['user', 'assistant', 'user', 'assistant']
    prompt = next(r for r in records if 'msg-B' in r.item_ids)
    assert prompt.text.count('Select this') == 2 and 'file-reference' in prompt.text
    assert 'audio.wav' in prompt.text and 'skill.md' in prompt.text and 'base64,AAAB' not in prompt.text
    command = next(r for r in records if 'cmd-B' in r.item_ids)
    assert command.turn_id == 'turn-B' and command.timestamp == '1970-01-01T00:02:25.032000Z'
    assert all(v in command.text for v in ('{"message":"literal-output"}', 'Exit code 4', 'Status: failed'))
    assert 'Select a color' in next(r.text for r in records if 'agent-B' in r.item_ids)
    assert any(r.kind == 'note' and 'Failure detail B' in r.text for r in records)
    assert all('private-content' not in r.text and 'Explicit summary' not in r.text for r in records)
    records, _ = cli.parse_session(normalized, include_reasoning_summaries=True, **OPTIONS)
    assert any('Explicit summary' in r.text for r in records)
    assert all('private-content' not in r.text for r in records)


@pytest.mark.parametrize('view', ['notLoaded', 'summary', 'futurePartial'])
def test_partial_history_never_published(view, thread, tmp_path):
    thread['turns'][1]['itemsView'] = view
    path = tmp_path / 'partial.jsonl'
    with pytest.raises(ValueError, match='partial itemsView'):
        write_thread(thread, path, provenance={})
    assert not path.exists()


@pytest.mark.parametrize('turns', [None, [], [{}], [{'id': 'a'}], [{'id': 'a', 'items': []}],
                                   [{'id': 'a', 'items': [None]}], [{'id': 'a', 'items': [{}]}],
                                   [{'id': 'a', 'items': []}, {'id': 'a', 'items': []}]])
def test_bad_source_not_exported_as_success(turns, tmp_path):
    path = tmp_path / 'failed.jsonl'
    with pytest.raises(ValueError):
        write_thread({'id': SID, 'turns': turns}, path, provenance={})
    assert not path.exists()


def test_serialization_failure_cleans_only_its_own_files(thread, tmp_path):
    path = tmp_path / 'source.jsonl'
    thread['turns'][-1]['items'][-1]['invalid'] = float('nan')
    with pytest.raises(ValueError):
        write_thread(thread, path, provenance={})
    assert not path.exists()
    path.write_bytes(b'existing')
    with pytest.raises(FileExistsError):
        write_thread(thread, path, provenance={})
    assert path.read_bytes() == b'existing'


def test_coverage_all_current_item_families_and_output_policy(thread, tmp_path):
    items = [
        {'type': 'functionCallOutput', 'output': [{'type': 'input_text', 'text': 'return body'}]},
        {'type': 'fileChange', 'status': 'completed', 'changes': [
            {'path': 'x.txt', 'kind': {'type': 'add'}, 'diff': '+added line'}]},
        {'type': 'mcpToolCall', 'server': 'docs', 'tool': 'fetch', 'arguments': {'id': 42},
         'result': {'content': [{'text': 'MCP returned'}]}, 'status': 'completed'},
        {'type': 'dynamicToolCall', 'tool': 'tool', 'contentItems': [{'type': 'inputText', 'text': 'dynamic output'}]},
        {'type': 'collabAgentToolCall', 'tool': 'spawnAgent', 'agentsStates': {'worker': 'done'}},
        {'type': 'subAgentActivity', 'kind': 'notification', 'agentThreadId': 'worker'},
        {'type': 'webSearch', 'query': 'search term', 'results': [{'title': 'search result'}]},
        {'type': 'imageView', 'path': 'image.png'}, {'type': 'sleep', 'durationMs': 2000},
        {'type': 'imageGeneration', 'status': 'completed', 'result': 'embedded-image-bytes'},
        {'type': 'visibleActivity', 'text': 'visible action'},
        {'type': 'hookPrompt', 'fragments': [{'text': 'hook display'}]},
        {'type': 'plan', 'text': 'steps'}, {'type': 'enteredReviewMode', 'review': 'started'},
        {'type': 'exitedReviewMode', 'review': 'review complete'}, {'type': 'contextCompaction'},
    ]
    thread['turns'][0]['items'].extend({**row, 'id': f'item-{n}'} for n, row in enumerate(items))
    path = tmp_path / 'activities.jsonl'
    write_thread(thread, path, provenance={})
    assert restore_thread(path) == thread
    full, meta = cli.parse_session(path, **OPTIONS)
    assert not meta['_unknown_event_types']
    rendered = '\n'.join(r.text for r in full)
    for fragment in ('return body', '+added line', 'MCP returned', 'dynamic output', 'search result',
                     'visible action', 'hook display', 'review complete', 'steps', 'image.png'):
        assert fragment in rendered
    assert 'embedded-image-bytes' not in rendered
    for policy in ({'tool_outputs': 'none'}, {'include_actions': False}):
        limited, meta = cli.parse_session(path, **{**OPTIONS, **policy})
        assert not meta['_unknown_event_types']
        text = '\n'.join(r.text for r in limited)
        assert not any(token in text for token in ('return body', '+added line', 'MCP returned', 'dynamic output',
                                                   'search result', 'visible action', 'literal-output'))


def test_unknown_tool_shaped_future_item_retained_and_reported(thread, tmp_path):
    thread['turns'][0]['items'].append({'type': 'futureToolCall', 'id': 'unknown', 'text': 'keep raw'})
    path = tmp_path / 'unknown.jsonl'
    info = write_thread(thread, path, provenance={})
    assert info['unknown_item_types'] == {'futureToolCall': 1}
    assert restore_thread(path) == thread
    for actions in (True, False):
        records, meta = cli.parse_session(path, **{**OPTIONS, 'include_actions': actions})
        assert sum(meta['_unknown_event_types'].values()) == 1
        assert all('keep raw' not in row.text for row in records)


def _run(normalized, tmp_path, *args):
    return subprocess.run([sys.executable, '-m', 'codex_exporter', '--jsonl', str(normalized),
        '--out-dir', str(tmp_path / 'out'), '--no-remember-out-dir', '--no-archive', '--no-progress',
        '--tokenizer', 'regex', '--json', '--strict-events', '--name', 'Synthetic conversation', *args],
        cwd=Path(__file__).resolve().parents[1], timeout=60, capture_output=True, encoding='utf-8',
        env={**os.environ, 'CODEX_HOME': str(tmp_path / 'empty'), 'CODEX_EXPORT_CONFIG': str(tmp_path / 'prefs')})


@pytest.mark.parametrize('renderer', ['--fast', '--no-fast'])
@pytest.mark.parametrize('bounded', [False, True])
def test_normalized_source_cli_roundtrip_uses_same_strict_selection_policy(normalized, thread, tmp_path, renderer, bounded):
    proc = _run(normalized, tmp_path, '--mode', 'thread', renderer, *(['--since-turn', '2'] if bounded else []))
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    source = Path(result['source_copy'])
    markdown = Path(result['file']).read_text(encoding='utf-8')
    assert result['source_copy_sha256'] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert all(v in markdown for v in ('Last reply', 'literal-output', 'Failure detail B', 'audio.wav'))
    if bounded:
        assert 'Earlier hidden' not in markdown and b'Earlier hidden' not in source.read_bytes()
        with pytest.raises(ValueError):
            restore_thread(source)
    else:
        assert restore_thread(source) == thread


@pytest.mark.parametrize('mode,extra,kept,excluded', [
    ('turn', ['--response', '2'], ['Select this', 'literal-output', 'Last reply'], ['Earlier hidden']),
    ('response', ['--response', '2'], ['Last reply', 'literal-output'], ['Earlier hidden', 'Select this']),
    ('last-response', [], ['Last reply', 'literal-output'], ['Earlier hidden', 'Select this']),
    ('last-assistant', [], ['Last reply'], ['Earlier hidden', 'Select this', 'literal-output']),
    ('last-substantial', ['--min-chars', '1'], ['Last reply'], ['Earlier hidden', 'Select this', 'literal-output']),
    ('message', ['--message', '3'], ['Select this'], ['Earlier hidden', 'Last reply', 'literal-output']),
    ('range', ['--from-message', '3', '--to-message', '4'], ['Select this', 'Last reply'], ['Earlier hidden', 'literal-output']),
    ('chat', [], ['Earlier hidden', 'Select this', 'Last reply'], ['literal-output', 'Failure detail B']),
    ('actions', [], ['literal-output'], ['Earlier hidden', 'Select this', 'Last reply']),
    ('chat-actions', [], ['Earlier hidden', 'Select this', 'Last reply', 'literal-output'], []),
])
def test_all_selection_modes_match_normalized_source_scope(normalized, tmp_path, mode, extra, kept, excluded):
    proc = _run(normalized, tmp_path, '--mode', mode, *extra)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    for field in ('source_copy', 'file'):
        body = Path(result[field]).read_text(encoding='utf-8')
        for fragment in kept:
            assert fragment in body
        for fragment in excluded:
            assert fragment not in body


@pytest.mark.parametrize('renderer', ['--fast', '--no-fast'])
def test_strict_future_items_fail_without_publication(thread, tmp_path, renderer):
    thread['turns'][0]['items'].append({'type': 'newTool', 'id': 'future', 'text': 'new type'})
    path = tmp_path / 'unsupported.jsonl'
    write_thread(thread, path, provenance={})
    proc = _run(path, tmp_path, '--mode', 'thread', renderer)
    assert proc.returncode != 0
    assert 'unknown' in proc.stderr.casefold()
    assert not list((tmp_path / 'out').glob('*.md'))


@pytest.mark.parametrize('context,flag,value', [
    ('thread', 'nextCursor', 'unread'), ('thread', 'hasMore', True), ('thread', 'turnCount', 3),
    ('turn', 'itemCount', 12), ('turn', 'itemsNextCursor', 'unread'), ('turn', 'hasMoreItems', True),
    ('turn', 'itemsTruncated', True), ('item', 'outputDeferred', True), ('item', 'id', 'agent-A'),
])
def test_imported_partial_deferred_or_duplicate_history_is_rejected(thread, tmp_path, context, flag, value):
    turn = thread['turns'][0]
    target = {'thread': thread, 'turn': turn, 'item': turn['items'][0]}[context]
    target[flag] = value
    path = tmp_path / 'partial.jsonl'
    with pytest.raises(ValueError):
        write_thread(thread, path, provenance={})
    assert not path.exists()


def test_steering_prompt_without_recorded_time_does_not_inherit_first_prompt_time(thread, tmp_path):
    thread['turns'][0]['items'].append({'type': 'userMessage', 'id': 'later',
                                         'content': [{'type': 'text', 'text': 'Follow-up'}]})
    path = tmp_path / 'steering.jsonl'
    info = write_thread(thread, path, provenance={'active': True})
    assert info['in_progress']
    assert [t.timestamp for t in index_turns(path).turns][:2] == ['1970-01-01T00:00:00Z', '']


def test_archive_only_recovers_every_wire_field_including_unrendered_items(normalized, tmp_path, thread):
    proc = _run(normalized, tmp_path, '--mode', 'thread', '--fast', '--archive', '--archive-cleanup',
                '--archive-backend', 'python', '--archive-method', 'Deflate')
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result['archive_verified'] and result['loose_files_removed']
    with zipfile.ZipFile(result['archives'][0]) as archive:
        assert archive.testzip() is None
        raw = archive.read(result['archived_source'])
        assert raw == normalized.read_bytes()
        assert b'private-content' not in archive.read(result['archived_markdown'])
    recovered = tmp_path / 'restored.jsonl'
    recovered.write_bytes(raw)
    assert restore_thread(recovered) == thread
