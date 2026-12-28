"""Exercise source selection through the public CLI without using a real account."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import zipfile

import pytest

from codex_exporter import cli, cloud_rpc, cloud_web, cloud_sources, modern
from codex_exporter.cloud_records import restore_thread

ID = '10000000-1111-4222-8333-123456789abc'
LINK = f'codex://threads/{ID}?hostId=durable'
PAGE = f'https://chatgpt.com/local/{ID}'
SHARE = 'https://chatgpt.com/s/cx_' + '12' * 16


def history(sid=ID):
    return {'id': sid, 'name': 'title from original prompt', 'updatedAt': 123, 'unknownField': 'secret header',
            'turns': [{'id': f't{i}', 'items': [
                {'type': 'userMessage', 'id': f'u{i}', 'content': [{'type': 'text', 'text': f'prompt {i}'}]},
                {'type': 'agentMessage', 'id': f'a{i}', 'text': f'reply {i}'}]} for i in (1, 2)]}


@pytest.fixture
def call(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'home'))
    monkeypatch.setenv('CODEX_EXPORT_CONFIG', str(tmp_path / 'config'))
    monkeypatch.setattr(cloud_rpc, 'read_thread', lambda *a, **k: pytest.fail('unexpected server access'))
    monkeypatch.setattr(cloud_rpc, 'list_threads', lambda *a, **k: pytest.fail('unexpected catalog request'))
    monkeypatch.setattr(cloud_web, 'read_web', lambda *a, **k: pytest.fail('unexpected browser access'))

    def invoke(*args, error=False, inspect=False):
        suffix = [] if inspect else ['--tokenizer', 'regex', '--no-remember-out-dir', '--no-archive',
                                    '--out-dir', str(tmp_path / 'outputs')]
        monkeypatch.setattr(sys, 'argv', ['codex-export', '--json', '--no-progress', *map(str, args), *suffix])
        if error:
            with pytest.raises(SystemExit) as exit:
                cli.main()
            assert exit.value.code == 2
            captured = capsys.readouterr()
            assert captured.out == ''
            return captured.err
        assert cli.main() == 0
        captured = capsys.readouterr()
        assert 'codex-cloud-' not in captured.out
        return json.loads(captured.out)
    return invoke


@pytest.mark.parametrize('bad', ['https://chatgpt.com.evil.invalid/local/' + ID,
    'https://foreign.invalid@chatgpt.com/local/' + ID, 'https://chatgpt.com/local/../' + ID,
    'javascript:alert(1)', 'http://chatgpt.com/s/cx_' + 'a'*32, 'codex://threads/foo',
    'codex://threads/' + ID + '?hostId=x&hostId=y', PAGE + '%2f', ' --string', SHARE + '/x'])
def test_refuse_ambiguous_links(bad):
    with pytest.raises(ValueError):
        cloud_sources.reference(bad)


@pytest.mark.parametrize('args', [
    (LINK, '--cloud-strict'), (SHARE, '--cloud-endpoint', 'stdio'), (LINK, '--cloud-limit', '1'),
    ('--list-cloud', '--cloud-thread', ID), ('--cloud-all', '--cloud', ID), ('--cloud-web',),
    (LINK, '--cloud-endpoint', 'stdio', '--cloud-token-env', 'TEST_TOKEN'),
    ('--cloud-thread', ID, '--cloud-timeout', 'nan'), ('--cloud-thread', ID, '--redact'),
    ('--cloud-json', 'offline.json', '--cloud-endpoint', 'stdio'), (LINK, '--audit-sessions'),
    ('--cloud-thread', ID, '--cloud-strict', '--jsonl', 'test.jsonl'), (LINK, '--list-sessions', '--list-turns'),
    ('--cloud-thread', ID, '--cloud-strict', SHARE), ('--cloud', ID, '--cloud-profile', 'browser')])
def test_preflight_rejects_incompatible_requests(call, args):
    assert 'error:' in call(*args, error=True)


@pytest.mark.parametrize('fast', ['--fast', '--no-fast'])
def test_full_and_selected_source_scopes(tmp_path, call, fast):
    inp = tmp_path / 'source.json'
    inp.write_text(json.dumps({'result': {'thread': history()}}))
    full = call('--cloud-json', inp, fast)
    path = Path(full['source_copy'])
    assert restore_thread(path) == history()
    assert full['source_sha256'] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert full['source_snapshot']['cloud_source']['input_sha256'] == hashlib.sha256(inp.read_bytes()).hexdigest()
    assert b'acquired_at' not in path.read_bytes()
    assert 'acquired_at' in full['source_snapshot']['cloud_source']
    assert full['source_snapshot']['original_source'] == full['source_jsonl']
    for source_args in [('--cloud-json', inp), ('--jsonl', path, '--mode', 'thread')]:
        info = call(*source_args, '--list-turns')
        assert info['cloud_source']['thread_id'] == ID and len(info['turns']) == 2
        assert info['source_prefix_sha256'] == full['source_sha256']
        result = call(*source_args, fast, '--since-id', 't2')
        manifest = json.loads(Path(result['manifest']).read_text(encoding='utf8'))
        scope = manifest.get('source_sha256_scope') or manifest['source']['sha256_scope']
        assert scope == 'selected_normalized_cloud_jsonl'
        for field in ('file', 'source_copy'):
            body = Path(result[field]).read_bytes()
            assert b'reply 2' in body
            assert not any(v in body for v in (b'prompt 1', b'secret header', b'title from original prompt'))
        with pytest.raises(ValueError):
            restore_thread(Path(result['source_copy']))


def test_account_export_list_and_select(tmp_path, call):
    path = tmp_path / 'data.zip'
    with zipfile.ZipFile(path, 'w') as out:
        out.writestr('codex/threads.json', json.dumps([history(), history('other')]))
        out.writestr('documents.json', 'irrelevant')
    listed = call('--list-cloud', '--cloud-export', path)
    assert listed['count'] == 2
    assert restore_thread(Path(call('--cloud-export', path, '--session-id', LINK)['source_copy'])) == history()
    assert 'not found' in call('--cloud-export', path, LINK, '--cloud', 'missing', error=True)


def test_durable_and_local_are_one_web_capture_and_share_is_separate(monkeypatch, tmp_path, call):
    seen = []
    def read(url, **kwargs):
        seen.append(url)
        data = history(ID if url == PAGE else 'synthetic-share')
        return {'thread': data, 'web': {'scope': 'visible_snapshot', 'complete': False}}
    monkeypatch.setattr(cloud_web, 'read_web', read)
    ids = tmp_path / 'batch.txt'
    ids.write_text(f'# ignore\n{LINK}\n\n{PAGE}?tracking=x\n{SHARE}#ignored\n', encoding='utf-8-sig')
    rows = call('--cloud-sessions-file', ids)
    assert seen == [PAGE, SHARE] and len(rows) == 2
    for row in rows:
        assert not row['source_snapshot']['cloud_source']['complete']
        assert 'Visible ChatGPT snapshot only' in Path(row['file']).read_text(encoding='utf8')


def test_explicit_strict_read_and_catalog(monkeypatch, call):
    def read(sid, **options):
        assert options['endpoint'] == 'stdio'
        return {'thread': history(sid), 'rpc': {'scope': 'app_server_persisted_history',
            'updated_at_after_read': 123, 'pagination_exhausted': True}}
    monkeypatch.setattr(cloud_rpc, 'read_thread', read)
    result = call(LINK, PAGE, '--cloud-endpoint', 'stdio', '--cloud-strict')
    assert restore_thread(Path(result['source_copy'])) == history()
    def listing(**options):
        assert options['archived'] and options['limit'] == 1
        return [history()]
    monkeypatch.setattr(cloud_rpc, 'list_threads', listing)
    opts = ['--cloud-limit', '1', '--cloud-archived']
    assert call('--list-cloud', *opts)['threads'][0]['id'] == ID
    assert call('--cloud-all', *opts, '--last', '1')['session_id'] == ID


@pytest.mark.parametrize('override', [{'updated_at_changed': True}, {'active': True}, {'empty_turns': 1},
    {'pagination_exhausted': False}, {'updated_at_after_read': None}, {'updated_at_after_read': 456}])
def test_strict_fails_closed(override, monkeypatch, call, tmp_path):
    monkeypatch.setattr(cloud_rpc, 'read_thread', lambda sid, **k: {'thread': history(sid), 'rpc': {
        'scope': 'app_server_persisted_history', 'pagination_exhausted': True,
        'updated_at_after_read': 123, **override}})
    assert 'Strict history' in call('--cloud', ID, '--require-full-history', error=True)
    assert not (tmp_path / 'outputs').exists()


@pytest.mark.parametrize('fields', [{'hasMore': True}, {'nextCursor': ''}, {'truncated': True},
                                    {'error': {'code': 2}}, {'turns': []}])
def test_incomplete_payload_rejected(fields, call, tmp_path):
    path = tmp_path / 'partial.json'
    path.write_text(json.dumps({'thread': history(), **fields}))
    assert 'error:' in call('--cloud-json', path, error=True)


def test_inspect_and_latest_distinguish_index_caches_and_backups(tmp_path, call):
    home = tmp_path / 'home'
    root = home / 'sessions'
    root.mkdir(parents=True)
    rollout = root / f'rollout-{ID}.jsonl'
    rollout.write_text('sample')
    (root / 'session_index.jsonl').write_text('metadata')
    for subtree in ('codex-remote-attachments', 'generated_images', 'repair-backup/sessions'):
        folder = home / subtree / ID
        folder.mkdir(parents=True)
        (folder / f'{ID}.jsonl').write_text('shadow')
    with sqlite3.connect(home/'state_5.sqlite') as db:
        db.execute('CREATE TABLE threads (id TEXT, history_mode TEXT, name TEXT)')
        db.execute('INSERT INTO threads VALUES (?,?,?)', (ID, 'paginated', 'Updated'))
    report = call('--inspect-thread', LINK, inspect=True)
    assert report['local_rollout']['size_bytes'] == 6
    assert report['indexed'] and report['history_mode'] == 'paginated'
    assert report['artifact_directories']['codex-remote-attachments']['files'] == 1
    assert not report['network_requested']
    assert cli.latest_session_file() == rollout
    assert modern.audit(home)['rollout_bytes'] == 6
    assert modern.discover(home)[0]['title'] == 'Updated'
    assert call('--inspect-thread', SHARE, inspect=True)['thread_id'] is None
    rollout.unlink()
    report = call('--inspect-thread', PAGE, inspect=True)
    assert report['local_rollout'] is None and report['indexed']
    with pytest.raises(FileNotFoundError):
        cli.latest_session_file()


def test_batch_indexed_once_and_skip_symlink(tmp_path, call, monkeypatch):
    home = tmp_path / 'home'
    root = home / 'sessions'
    root.mkdir(parents=True)
    second = 'f' + ID[1:]
    for key in [ID, second]:
        (root / f'{key}.jsonl').write_bytes((Path(__file__).parent / 'fixtures/sample-session.jsonl').read_bytes())
    if os.name == 'posix':
        (root / ('a' + ID[1:] + '.jsonl')).symlink_to(root / (ID + '.jsonl'))
        (root / 'loop').symlink_to(root, target_is_directory=True)
    assert len(modern.discover(home)) == 2
    original = modern.discover
    seen = []
    def count(path):
        seen.append(path)
        return original(path)
    monkeypatch.setattr(modern, 'discover', count)
    assert len(call('--list-turns', ID, second)) == 2
    assert len(seen) == 1
