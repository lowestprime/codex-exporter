"""Offline v1 projections use synthetic data only. No browser or server required."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import sys
import zipfile

import pytest

from codex_exporter import cli
from codex_exporter.cloud_records import read_shared_json, restore_shared_json, restore_thread, write_thread
from codex_exporter.selection import excerpt_turns, index_turns, resolve_since
from codex_exporter.snapshot import snapshot_source


@pytest.fixture
def share():
    return {'version': 1, 'title': 'Saved conversation 🪐', 'extra': {'string': 'sensitive header'},
            'turns': [
                {'items': [{'type': 'userMessage', 'content': [{'type': 'text', 'text': 'Earlier prompt'}]},
                           {'type': 'agentMessage', 'text': 'Earlier reply'}]},
                {'id': 'second', 'status': 'completed', 'items': [
                    {'type': 'userMessage', 'id': 'prompt', 'content': [
                        {'type': 'text', 'text': 'Later request'}, {'type': 'file', 'fileId': 'sample.pdf'}]},
                    {'type': 'commandExecution', 'command': 'echo sample', 'aggregatedOutput': 'literal result',
                     'status': 'completed', 'exitCode': 0},
                    {'type': 'agentMessage', 'text': 'Later response'}]}]}


def _save(tmp_path, obj):
    path = tmp_path / 'input file.json'
    text = json.dumps(obj, ensure_ascii=False, indent=2).replace('\n', '\r\n') + ' \r\n'
    path.write_bytes(text.encode('utf-8-sig'))
    return path


def test_saved_bytes_exact_even_with_missing_ids_and_bom(share, tmp_path):
    path = _save(tmp_path, share)
    original = path.read_bytes()
    thread, details = read_shared_json(path)
    assert details['scope'] == 'shared_projection'
    assert details['shared_version'] == 1
    assert not details['complete'] and not details['server_completeness_verified']
    assert details['input_sha256'] == hashlib.sha256(original).hexdigest()
    assert details['synthetic_thread_id']
    assert details['synthetic_turn_count'] == 1 and details['synthetic_item_count'] == 4
    assert thread['name'] == share['title']
    assert thread['turns'][1]['id'] == 'second' and thread['turns'][1]['items'][0]['id'] == 'prompt'
    output = tmp_path / 'full.jsonl'
    info = write_thread(thread, output, provenance=details)
    assert info['item_count'] == 5 and info['turn_count'] == 2
    assert restore_thread(output) == thread
    assert restore_shared_json(output) == original == path.read_bytes()
    assert json.loads(restore_shared_json(output)) == share
    encoded = base64.b64encode(original)
    assert output.read_bytes().count(encoded) == 1
    assert encoded not in json.dumps(info).encode()
    assert 'sensitive header' not in json.dumps(info)
    rows, meta = cli.parse_session(output, include_actions=True, tool_outputs='full',
                                   strip=False, max_tool_chars=20, max_line_chars=100, max_repeated_lines=20)
    assert not meta['_unknown_event_types']
    joined = '\n'.join(r.text for r in rows)
    assert all(s in joined for s in ('Earlier prompt', 'Later response', 'literal result', 'sample.pdf'))
    assert 'shared_json_base64' not in joined and 'sensitive header' not in joined


def test_excerpt_has_no_whole_input_or_other_turn(share, tmp_path):
    path = _save(tmp_path, share)
    thread, details = read_shared_json(path)
    output = tmp_path / 'shared.jsonl'
    write_thread(thread, output, provenance=details)
    with snapshot_source(output) as snap:
        idx = index_turns(snap)
        assert len(idx.turns) == 2
        assert resolve_since(idx, 'id:second').number == 2
        assert resolve_since(idx, 'id:prompt').number == 2
        for n in (1, 2):
            excerpt = excerpt_turns(snap, n, n, index=idx)
            raw = excerpt.path.read_bytes()
            assert b'shared_json_base64' not in raw and b'sensitive header' not in raw
            assert (b'Later response' if n == 1 else b'Earlier prompt') not in raw
            with pytest.raises(ValueError, match='excerpt'):
                restore_shared_json(excerpt.path)


def test_ids_survive_formatting_changes_and_aliases(share, tmp_path):
    path = _save(tmp_path, share)
    first, d1 = read_shared_json(path)
    path.write_text(json.dumps(share, sort_keys=True), encoding='utf-8')
    again, d2 = read_shared_json(path)
    assert first['id'] == again['id'] and first['turns'] == again['turns']
    assert d1['input_sha256'] != d2['input_sha256']
    share['threadId'] = 'project-thread'
    share['turns'][0]['turn_id'] = 'turn-A'
    share['turns'][0]['items'][1]['itemId'] = 'answer-A'
    thread, details = read_shared_json(_save(tmp_path, share))
    assert not details['synthetic_thread_id'] and not details['synthetic_turn_count']
    assert thread['id'] == 'project-thread' and thread['turns'][0]['id'] == 'turn-A'
    assert thread['turns'][0]['items'][1]['id'] == 'answer-A'


def test_unknown_items_are_preserved_for_audit(share, tmp_path):
    share['turns'][0]['items'].append({'type': 'futureAction', 'unknown': 'raw only'})
    thread, details = read_shared_json(_save(tmp_path, share))
    out = tmp_path / 'projection.jsonl'
    info = write_thread(thread, out, provenance=details)
    assert info['unknown_item_types'] == {'futureAction': 1}
    assert json.loads(restore_shared_json(out)) == share


@pytest.mark.parametrize('field', ['digest', 'original', 'normalized'])
def test_restore_detects_corruption(share, tmp_path, field):
    thread, details = read_shared_json(_save(tmp_path, share))
    out = tmp_path / 'projection.jsonl'
    write_thread(thread, out, provenance=details)
    rows = [json.loads(row) for row in out.read_bytes().splitlines()]
    if field == 'digest':
        rows[0]['payload']['cloud_source']['input_sha256'] = '0' * 64
    elif field == 'original':
        rows[1]['cloud_record']['data']['shared_json_base64'] = '!invalid'
    else:
        rows[2]['payload']['item']['content'][0]['text'] = 'changed'
    out.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
    with pytest.raises(ValueError):
        restore_shared_json(out)


@pytest.mark.parametrize('scope,key,value', [
    ('root', 'version', True), ('root', 'version', 1.0), ('root', 'version', '1'), ('root', 'version', 2),
    ('root', 'title', ''), ('root', 'title', {}), ('root', 'turns', []), ('root', 'turns', [None]),
    ('root', 'nextCursor', 'token'), ('root', 'hasMoreTurns', True), ('root', 'turnCount', 9),
    ('root', 'has_more_turns', True), ('root', 'turn_count', 0), ('root', 'turns_view', 'summary'),
    ('root', 'error', 'restricted'), ('root', 'id', '../unsafe'), ('root', 'thread', {}),
    ('turn', 'items', []), ('turn', 'items', [None]), ('turn', 'items', [{'type': 'unknown'}]),
    ('turn', 'items', [{'type': 'commandExecution'}]), ('turn', 'items_next_cursor', 'missing'),
    ('turn', 'itemsView', 'summary'), ('turn', 'itemsTruncated', True), ('turn', 'itemCount', 0),
    ('turn', 'itemsNextCursor', 'pending'), ('turn', 'id', 'second'),
    ('item', 'type', None), ('item', 'outputDeferred', True), ('item', 'content', []),
    ('item', 'content', [{'type': 'text'}]), ('item', 'id', '  '), ('item', 'content', [3]),
    ('item', 'content', [{'type': 'unknownMessagePart'}]), ('item', 'output_deferred', True),
    ('item', 'message', 'ambiguous second body'), ('item', 'has_more', True),
])
def test_reject_partial_or_malformed_shared_data(tmp_path, share, scope, key, value):
    turn = share['turns'][0]
    target = {'root': share, 'turn': turn, 'item': turn['items'][0]}[scope]
    target[key] = value
    with pytest.raises(ValueError):
        read_shared_json(_save(tmp_path, share))


@pytest.mark.parametrize('raw', [
    b'{"version":1,"version":1}', b'{"version":1,"extra":NaN}', b'{"version":1,"huge":1e9999}',
    b'{"version":1,"extra":"\\ud800"}', b'{"title":"\\udc00"}', b'\xff', b'[]', b'{}',
    b'<html>Sign in</html>', b'{"version":1,"title":"x","turns":[',
])
def test_malformed_saved_json_does_not_echo_input(tmp_path, raw):
    path = tmp_path / 'synthetic.json'
    path.write_bytes(raw)
    with pytest.raises(ValueError) as error:
        read_shared_json(path)
    assert 'Sign in' not in str(error.value)


@pytest.fixture
def invoke(monkeypatch, tmp_path, capsys):
    from codex_exporter import cloud_rpc, cloud_web
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'empty-home'))
    monkeypatch.setenv('CODEX_EXPORT_CONFIG', str(tmp_path / 'preferences'))
    for module, func in ((cloud_rpc, 'read_thread'), (cloud_rpc, 'list_threads'), (cloud_web, 'read_web')):
        monkeypatch.setattr(module, func, lambda *args, **kwargs: pytest.fail('unexpected network or server call'))

    def run(source, *args, fail=False, as_json=True):
        argv = ['codex-export', '--shared-thread-json', str(source), '--no-pager', '--no-progress',
                '--no-remember-out-dir', '--tokenizer', 'regex',
                '--out-dir', str(tmp_path / 'out'), *args]
        if '--archive' not in args:
            argv.append('--no-archive')
        if as_json:
            argv.append('--json')
        monkeypatch.setattr(sys, 'argv', argv)
        if fail:
            with pytest.raises((SystemExit, RuntimeError)) as exc:
                cli.main()
            captured = capsys.readouterr()
            assert not captured.out
            if isinstance(exc.value, SystemExit):
                assert exc.value.code
            return captured.err + str(exc.value)
        assert cli.main() == 0
        captured = capsys.readouterr()
        assert 'shared_json_base64' not in captured.out
        return json.loads(captured.out) if as_json else captured.out
    return run


def test_cli_offline_session_and_turn_catalog_never_access_account(invoke, share, tmp_path):
    path = _save(tmp_path, share)
    sessions = invoke(path, '--list-sessions')
    thread, _ = read_shared_json(path)
    assert len(sessions) == 1 and sessions[0]['session_id'] == thread['id']
    assert sessions[0]['history_scope'] == 'shared_projection'
    assert sessions[0]['title'] == share['title']
    text = invoke(path, '--list-sessions', as_json=False)
    assert 'Saved conversation' in text
    turns = invoke(path, '--list-turns')
    assert turns['cloud_source']['scope'] == 'shared_projection'
    assert len(turns['turns']) == 2
    assert not list(tmp_path.rglob('*.md'))


@pytest.mark.parametrize('renderer', ['--fast', '--no-fast'])
@pytest.mark.parametrize('bounded', [False, True])
def test_cli_share_provenance_and_selection(invoke, share, tmp_path, renderer, bounded):
    path = _save(tmp_path, share)
    result = invoke(path, '--mode', 'thread', renderer, '--strict-events',
                    *(['--since-turn', '2'] if bounded else []))
    output = Path(result['source_copy'])
    rendered = Path(result['file']).read_text(encoding='utf-8')
    info = result['source_snapshot']['cloud_source']
    manifest = json.loads(Path(result['manifest']).read_bytes())
    assert manifest['source_snapshot']['cloud_source'] == info
    assert info['scope'] == 'shared_projection' and not info['complete']
    assert info['input_sha256'] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert 'shared_json_base64' not in rendered and 'shared_json_base64' not in json.dumps(manifest)
    assert 'literal result' in rendered and 'Later response' in rendered
    assert 'shared snapshot' in rendered.lower()
    if bounded:
        assert 'Earlier prompt' not in rendered and b'shared_json_base64' not in output.read_bytes()
        with pytest.raises(ValueError):
            restore_shared_json(output)
    else:
        assert restore_shared_json(output) == path.read_bytes()


@pytest.mark.parametrize('options', [
    ('--cloud-web',), ('--cloud-endpoint', 'stdio'), ('--require-full-history',),
    ('--source', 'local', '--list-sessions'), ('--cloud-thread', 'other'), ('--cloud-all',),
])
def test_cli_share_preflight_refuses_network_or_conflicting_inputs(invoke, share, tmp_path, options):
    assert 'error' in invoke(_save(tmp_path, share), *options, fail=True).lower()
    assert not list(tmp_path.rglob('*.md'))


def test_cli_unknown_share_item_strict_and_sidecar(invoke, share, tmp_path):
    share['turns'][0]['items'].append({'type': 'unknownResult', 'text': 'sidecar content'})
    path = _save(tmp_path, share)
    assert 'unknown' in invoke(path, '--fast', '--strict-events', fail=True).lower()
    assert not list(tmp_path.rglob('*.md'))
    result = invoke(path, '--fast', '--unknown-events', 'sidecar')
    sidecar = Path(result['unknown_sidecar']).read_bytes()
    assert b'sidecar content' in sidecar and b'shared_json_base64' not in sidecar
    assert restore_shared_json(Path(result['source_copy'])) == path.read_bytes()


def test_share_zip_source_is_exactly_recoverable_after_cleanup(invoke, share, tmp_path):
    path = _save(tmp_path, share)
    result = invoke(path, '--fast', '--archive', '--archive-cleanup',
                    '--archive-backend', 'python', '--archive-method', 'Deflate')
    assert result['archive_verified'] and result['loose_files_removed']
    restored = tmp_path / 'restored.jsonl'
    with zipfile.ZipFile(result['archives'][0]) as archive:
        assert archive.testzip() is None
        restored.write_bytes(archive.read(result['archived_source']))
        for name in archive.namelist():
            if name != result['archived_source']:
                assert b'shared_json_base64' not in archive.read(name)
    assert restore_shared_json(restored) == path.read_bytes()


def test_no_source_copy_does_not_publish_raw_shared_bytes(invoke, share, tmp_path):
    path = _save(tmp_path, share)
    output = invoke(path, '--fast', '--no-source-copy')
    assert not output.get('source_copy')
    assert not list((tmp_path / 'out').rglob('*.jsonl'))
    for field in ['file', 'manifest']:
        text = Path(output[field]).read_bytes()
        assert b'shared_json_base64' not in text and b'sensitive header' not in text
        assert base64.b64encode(path.read_bytes()) not in text
