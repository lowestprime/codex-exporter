"""Cross-source catalog and chooser behavior with no private files or network."""
import io
import json
from pathlib import Path
import sqlite3
import sys

import pytest

from codex_exporter import cli, cloud_rpc, cloud_web, browser
from codex_exporter.cloud_records import restore_thread


def sid(index):
    return f'bbbbbbbb-1111-4111-8111-{index:012d}'


def thread(index, project, archived=False):
    return {'id': sid(index), 'name': f'From server {index}', 'cwd': '/srv/' + project,
            'source': 'cli', 'updatedAt': 1700000000 + index, 'archived': archived, 'turns': [
                {'id': 't1', 'items': [{'id': 'p1', 'type': 'userMessage',
                  'content': [{'type': 'text', 'text': 'question'}]},
                  {'id': 'a1', 'type': 'agentMessage', 'text': 'answer'}]}]}


@pytest.fixture
def case(tmp_path, monkeypatch, capsys):
    home = tmp_path / 'home'
    root = home / 'sessions'
    root.mkdir(parents=True)
    monkeypatch.setenv('CODEX_HOME', str(home))
    monkeypatch.setenv('CODEX_EXPORT_CONFIG', str(tmp_path / 'prefs'))
    monkeypatch.setenv('COLUMNS', '165')
    archive = tmp_path / 'data.json'
    archive.write_text(json.dumps([thread(1, 'alpha'), thread(5, 'B.C'), thread(6, 'Beta', True)]))
    with sqlite3.connect(home / 'state_5.sqlite') as db:
        db.execute('CREATE TABLE threads (id TEXT, cwd TEXT, title TEXT, source TEXT, archived INTEGER, project_id TEXT)')
        for n, name, role in [(1, 'Alpha', 'cli'), (2, 'ALPHA', 'subagent'), (3, 'Alpha extra', 'cli'),
                              (4, 'B.C', 'unknown'), (7, 'Other', 'exec')]:
            path = root / ('rollout-' + sid(n) + '.jsonl')
            path.write_text(json.dumps({'type':'session_meta','payload':{'id':sid(n)}}) + '\n'
                            + json.dumps({'type':'event_msg','payload':{'type':'user_message','message':'q'}}) + '\n')
            db.execute('INSERT INTO threads VALUES(?,?,?,?,?,?)', (sid(n), 'C:/work/' + name, f'Alpha | {n}',
                         role, int(n == 7), f'pid-{n}'))
    def call(*args, keys='', json_out=True, error=False):
        opts = ['--json'] if json_out else []
        monkeypatch.setattr(sys, 'argv', ['codex-export', *map(str, args), *opts, '--no-progress', '--no-archive',
                               '--tokenizer', 'regex', '--no-remember-out-dir', '--out-dir', str(tmp_path / 'out')])
        monkeypatch.setattr(sys, 'stdin', io.StringIO(keys))
        if error:
            with pytest.raises(SystemExit) as exit:
                cli.main()
            assert exit.value.code == 2
        else:
            assert cli.main() == 0
        out, err = capsys.readouterr()
        return (json.loads(out) if json_out and out else out), err
    return call, archive


def test_exact_union_before_sort_group_and_render(case):
    call, archive = case
    args = ['--list-sessions', '--project', 'alpha', '--project', 'B.C',
            '--no-pager', '--group-by', 'project', '--group-sort', 'count:desc', '--sort', 'id:desc']
    rows, _ = call(*args)
    assert [x['session_id'] for x in rows] == [sid(2), sid(1), sid(4)]
    assert [x['group_count'] for x in rows] == [2, 2, 1]
    assert [x['role'] for x in rows] == ['subagent', 'parent', 'unknown']
    out, _ = call(*args, json_out=False)
    assert out.count('| # |') == 2 and 'Alpha extra' not in out
    assert 'Alpha \\| 1' in out and '1 session,' in out
    for term in ['pid-1', 'C:\\work\\Alpha', 'Alpha']:
        rows, _ = call('--list-sessions', '--project', term, '--role', 'parent')
        assert [row['session_id'] for row in rows] == [sid(1)]
    assert not call('--list-sessions', '--project', 'alpha', '--case-sensitive')[0]
    assert not call('--list-sessions', '--project', 'BXC')[0]
    assert len(call('--list-sessions', '--projects', 'alpha', 'other', '--status', 'live')[0]) == 2


def test_account_and_local_overlap_and_single_catalog_selection(case):
    call, archive = case
    args = ['--cloud-export', archive, '--project', 'alpha', '--source', 'all']
    rows, _ = call('--list-sessions', *args, '--sort', 'origin:asc,id:asc')
    assert [(r['origin'],r['session_id']) for r in rows] == [('account', sid(1)), ('local', sid(1)), ('local', sid(2))]
    assert not rows[0]['size_known']
    selected, output = call('--browse', *args, '--sort', 'origin:asc,id:asc', '--pager', 'never', keys='1\n')
    assert restore_thread(Path(selected['source_copy'])) == thread(1, 'alpha')
    assert '3 matching sessions' in output and 'Page 1/' not in output
    result, _ = call('--source', 'cloud', '--cloud-export', archive, '--project', 'B.C')
    assert result['session_id'] == sid(5)
    assert 'No session records matched' in call('--source', 'cloud', '--cloud-export', archive,
                                                 '--project', 'unknown', error=True)[1]


def test_browser_selects_all_rows_after_200_and_groups(case):
    call, archive = case
    archive.write_text(json.dumps([thread(n, 'large') for n in range(1, 518)] + [thread(520, 'Small')]))
    args = ['--browse', '--source', 'cloud', '--cloud-export', archive, '--sort', 'id:asc']
    for switch in [['--no-pager'], ['--pager=never']]:
        result, err = call(*args, *switch, '--browse-page-size', '1', '--project', 'large', keys='517\n')
        assert result['session_id'] == sid(517) and '517 matching sessions' in err
        assert 'Page 1/' not in err and 'From server 517' in err and 'From server 520' not in err
    result, err = call(*args, '--no-pager', '--group-by', 'project', '--group-sort', 'count:desc', keys='1\n501\n')
    assert result['session_id'] == sid(501) and '2 matching projects' in err


def test_no_pager_preserves_terminal_scrollback_and_row_selection():
    class Tty(io.StringIO):
        def isatty(self):
            return True
    rows = [{'session_id': sid(n), 'path': str(n), 'title': f'Session {n}'} for n in range(1, 302)]
    screen = Tty()
    order = browser.browse_sessions(lambda: rows, no_pager=True, output_stream=screen, input_stream=io.StringIO('301\n'))
    assert order == [sid(301)]
    assert 'Session 301' in screen.getvalue() and '?1049' not in screen.getvalue()


def test_cloud_project_retrieves_only_selected_histories(case, monkeypatch):
    call, _ = case
    seen = []
    def listing(**kwargs):
        return [thread(9, 'older', True)] if kwargs['archived'] else [thread(5, 'first'), thread(8, 'second')]
    def read(key, **options):
        seen.append(key)
        return {'thread': thread(8, 'second'), 'rpc': {'scope':'app_server_persisted_history',
                'pagination_exhausted':True, 'updated_at_after_read':1700000008}}
    monkeypatch.setattr(cloud_rpc, 'list_threads', listing)
    monkeypatch.setattr(cloud_rpc, 'read_thread', read)
    rows, _ = call('--list-sessions', '--source', 'cloud', '--sort', 'modified:desc')
    assert [r['session_id'] for r in rows] == [sid(9), sid(8), sid(5)]
    assert not seen
    result, _ = call('--project', 'second', '--source', 'cloud', '--cloud-strict')
    assert result['session_id'] == sid(8) and seen == [sid(8)]


def test_link_routes_and_explicit_snapshot_listing(case, tmp_path, monkeypatch):
    call, archive = case
    def expect_page(url, **kwargs):
        assert url == 'https://chatgpt.com/local/' + sid(1)
        return {'thread': thread(1, 'web'), 'web': {'scope': 'visible_snapshot', 'complete': False}}
    monkeypatch.setattr(cloud_web, 'read_web', expect_page)
    link = f'codex://threads/{sid(1)}'
    rows, _ = call('--list-sessions', link + '?hostId=durable')
    assert rows[0]['origin'] == 'web'
    result, _ = call(link + '?hostId=local')
    assert result['session_id'] == sid(1) and 'cloud_source' not in result['source_snapshot']
    batch = tmp_path / 'mixed.txt'
    batch.write_text(link + '\n' + link + '?hostId=durable\n')
    result, _ = call('--sessions-file', batch)
    assert len(result) == 2


@pytest.mark.parametrize('option', [['--role', 'parent'], ['--group-by', 'origin'],
                       ['--list-sessions', '--group-sort', 'count:desc'],
                       ['--list-sessions', '--group-by', 'project', '--group-sort', 'nonsense'],
                       ['--browse', '--status', 'missing', '--browse-status', 'live'],
                       ['--project', '  ']])
def test_invalid_filters_are_not_ignored(case, option):
    assert 'error:' in case[0](*option, error=True)[1]
