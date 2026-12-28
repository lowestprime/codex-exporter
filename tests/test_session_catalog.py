"""Synthetic catalog metadata. No profile, network or real session data required."""
from pathlib import Path

import pytest

from codex_exporter.session_catalog import annotate_local, cloud_row, filter_rows, group_rows


def local(sid, cwd, size=10, mtime=5, **updates):
    return annotate_local(dict(session_id=sid, path=Path(sid + '.jsonl'), cwd=cwd,
                               source='filesystem', size=size, mtime=mtime, **updates))


def ids(rows):
    return [row['session_id'] for row in rows]


def labels(groups):
    return [key for key, _ in groups]


@pytest.mark.parametrize('origin', ['server', 'account', 'web'])
def test_remote_does_not_disclose_transcript_or_treat_host_path_as_local(origin):
    thread = dict(id='example', name='Review', preview='do not display', cwd='/work/Alpha',
                  projectId='p-1', path='/remote/file', turns=[{'items': ['private']}],
                  source='appServer', updatedAt=0, status={'type': 'notLoaded'})
    row = cloud_row(thread, origin=origin)
    assert row['project'] == 'Alpha' and row['project_id'] == 'p-1'
    assert row['title'] == 'Review' and row['origin'] == origin
    assert row['role'] == 'parent' and row['status'] == 'live' and row['thread_status'] == 'notLoaded'
    assert row['path'] is None and not row['missing_rollout'] and not row['size_known']
    assert row['mtime'] == 0 and row['modified'] == '1970-01-01T00:00:00Z'
    assert 'turns' not in row and 'private' not in repr(row) and '/remote/file' not in repr(row)
    assert 'do not display' not in repr(row)
    assert thread['path'] == '/remote/file' and thread['turns']


def test_local_supplements_preserve_original_and_missing_sentinel():
    source = dict(session_id='one', path=Path('a'), source='sqlite_path',
                  cwd='Q:/Repos/Work', project='work', size=0, mtime=0)
    row = annotate_local(source)
    assert row['origin'] == 'local' and row['role'] == 'unknown'
    assert row['size_known'] and row['modified'] and row['project'] == 'Work'
    assert row['path'] is source['path'] and row['source'] == source['source']
    assert 'role' not in source and source['project'] == 'work'
    missing = annotate_local({**source, 'path': None, 'archived': True})
    assert missing['missing_rollout'] and not missing['size_known'] and missing['mtime'] is None
    assert missing['status'] == 'missing' and missing['modified'] == ''


@pytest.mark.parametrize(('payload', 'role'), [
    ({'source': 'cli'}, 'parent'),
    ({'source': 'vscode'}, 'parent'),
    ({'source': 'exec'}, 'parent'),
    ({'thread_source': 'appServer'}, 'parent'),
    ({'source': {'subAgent': {'thread_spawn': {'depth': 1}}}}, 'subagent'),
    ({'thread_source': '{"subagent":{"thread_spawn":{"depth":2}}}'}, 'subagent'),
    ({'threadSource': 'subAgentCompact'}, 'subagent'),
    ({'sourceKind': 'subAgentOther'}, 'subagent'),
    ({'source': {'type': 'sub_agent_review'}}, 'subagent'),
    ({'source': 'cli', 'parentThreadId': 'root'}, 'subagent'),
    ({'parent_thread_id': 'root'}, 'subagent'),
    ({'agent_nickname': 'Helper'}, 'subagent'),
    ({'agentRole': 'reviewer'}, 'subagent'),
    ({'agentRole': None, 'agentNickname': None, 'sessionId': 'example-tree'}, 'unknown'),
    ({'forkedFromId': 'other'}, 'unknown'),
    ({'source': 'future_source'}, 'unknown'),
    ({'name': 'SUBAGENT', 'cwd': '/SUBAGENT/child', 'source': 'unknown'}, 'unknown'),
    ({'thread_source': '{bad JSON'}, 'unknown'),
])
def test_roles_from_metadata_only(payload, role):
    row = cloud_row({'id': 'example', **payload})
    assert row['role'] == role
    assert filter_rows([row], role=role) == [row]
    assert annotate_local({'path': Path('file'), **payload})['role'] == role


@pytest.mark.parametrize(('meta', 'name', 'cwd', 'pid'), [
    ({'working_directory': '/'}, '/', '/', ''),
    ({'workspaceRoot': 'C:\\'}, 'C:/', 'C:\\', ''),
    ({'workspace_path': '/work/Demo/'}, 'Demo', '/work/Demo/', ''),
    ({'project_id': 'id-only'}, 'id-only', '', 'id-only'),
    ({'projectName': 'Analyses', 'projectId': 'p-2'}, 'Analyses', '', 'p-2'),
    ({'project': {'name': 'Label', 'path': '/a/Directory', 'id': 'id-3'}}, 'Label', '/a/Directory', 'id-3'),
    ({'section': {'name': 'Pinned', 'id': 'section-only'}}, '', '', ''),
])
def test_project_metadata_and_roots(meta, name, cwd, pid):
    row = cloud_row({'id': 'example', **meta})
    assert (row['project'], row['cwd'], row['project_id']) == (name, cwd, pid)
    for selector in (name, cwd, pid):
        if selector:
            assert filter_rows([row], projects=[selector]) == [row]


def test_explicit_lowercase_project_name_and_mixed_case_leaf_are_distinct_aliases():
    row = cloud_row({'id': 'example', 'cwd': '/work/Foo', 'projectName': 'foo'})
    assert labels(group_rows([row], group_by='project', exact_case=True)) == ['foo']
    for alias in ('foo', 'Foo', '/work/Foo'):
        assert filter_rows([row], projects=[alias], exact_case=True) == [row]
    assert not filter_rows([row], projects=['FOO'], exact_case=True)


def test_exact_filters_literal_and_case_sensitive():
    rows = [local('a', r'\\?\C:\Repo\Alpha[1]', project='alpha[1]', project_id='p:one'),
            local('b', '/team/alpha[1]'), local('c', '/alpha1'),
            cloud_row({'id': 'd', 'project': {'id': 'ID+', 'name': 'Other', 'path': '/work/Test'}})]
    assert ids(filter_rows(rows, projects=('ALPHA[1]', 'id+'))) == ['a', 'b', 'd']
    assert ids(filter_rows(rows, projects='Alpha[1]', exact_case=True)) == ['a']
    assert ids(filter_rows(rows, projects=['alpha[1]'], exact_case=True)) == ['b']
    assert ids(filter_rows(rows, projects=['C:/Repo/Alpha[1]/'])) == ['a']
    assert ids(filter_rows(rows, projects=['p:ONE'])) == ['a']
    assert ids(filter_rows(rows, projects=['Test'])) == ['d']
    for value in ['.*', 'Alpha', 'ID', 'p:', '/work', 'alpha*']:
        assert not filter_rows(rows, projects=[value])


def test_paths_unc_and_absolute_root_stay_distinct():
    rows = [local('a', r'\\?\UNC\Host\Share\Study'),
            local('b', '//host/share/study'), local('c', '/'), local('d', ''), local('e', 'C:/')]
    assert ids(filter_rows(rows, projects=['//HOST/share/Study/'])) == ['a', 'b']
    assert ids(filter_rows(rows, projects=['/'])) == ['c']
    assert ids(filter_rows(rows, projects=['C:\\'])) == ['e']
    assert len(group_rows(rows, group_by='project-path')) == 4
    assert len(group_rows(rows, group_by='project-path', exact_case=True)) == 5


def test_filter_role_status_query_and_order():
    live = local('one', '/x/Alpha', title='A [literal] item', thread_source='cli')
    archived = cloud_row({'id': 'two', 'cwd': '/y/Alpha', 'source': 'subAgent', 'preview': 'Two'}, archived=True)
    missing = annotate_local({'session_id': 'three', 'path': None, 'archived': True})
    rows = [archived, live, missing]
    assert ids(filter_rows(rows, status='live')) == ['one']
    assert ids(filter_rows(rows, status='available')) == ['two', 'one']
    assert ids(filter_rows(rows, status='archived')) == ['two', 'three']
    assert ids(filter_rows(rows, status='missing')) == ['three']
    assert filter_rows(rows, projects=['Alpha'], status='available', role='parent', query='[literal] ONE') == [live]
    assert not filter_rows(rows, query='[LITERAL]', exact_case=True)
    assert not filter_rows(rows, query='.*')
    assert filter_rows(rows, role='unknown') == [missing]


def test_group_by_project_case_and_by_path_independently():
    rows = [local('b', '/two/Alpha'), local('a', '/one/alpha'), local('c', '/two/Alpha')]
    assert group_rows(iter(rows)) == [('', rows)]
    assert group_rows(rows, group_by='project') == [('Alpha', rows)]
    assert len(group_rows(rows, group_by='project', exact_case=True)) == 2
    paths = group_rows(rows, group_by='project-path')
    assert labels(paths) == ['/one/alpha', '/two/Alpha']
    assert ids(paths[1][1]) == ['b', 'c'] and paths[1][1][0] is rows[0]


def test_group_sort_total_size_latest_known_and_unknowns_last():
    rows = [local('z', '/Z', 0, 0), local('b', '/B', 5, 2), local('a', '/A', 3, 1),
            local('a2', '/A', 7, 3), cloud_row({'id': 'd', 'cwd': '/D'}),
            local('c', '/C', 200, 7), cloud_row({'id': 'cc', 'cwd': '/C'})]
    def names(order):
        return labels(group_rows(rows, group_by='project', group_sort=order))
    assert names('project:desc') == ['Z', 'D', 'C', 'B', 'A']
    assert names('size:asc') == ['Z', 'B', 'A', 'D', 'C']
    assert names('size:desc') == ['A', 'B', 'Z', 'D', 'C']
    assert names('count:desc') == ['A', 'C', 'Z', 'B', 'D']
    assert names('modified:asc') == ['Z', 'B', 'A', 'C', 'D']
    assert names('modified:desc') == ['C', 'A', 'B', 'Z', 'D']
    assert labels(group_rows(rows, group_by='origin')) == ['local', 'server']
    assert labels(group_rows(rows, group_by='role')) == ['unknown']


def test_time_variants_and_bad_metadata():
    assert cloud_row({'id': 'a', 'updated_at': '2026-01-01T02:00:00+02:00'})['modified'] == '2026-01-01T00:00:00Z'
    assert cloud_row({'id': 'b', 'updatedAtMs': 1000})['mtime'] == 1
    for v in [float('nan'), float('inf'), {}, True, 'malformed', '2026-01-01']:
        assert cloud_row({'id': 'a', 'updatedAt': v})['mtime'] is None
    for args in ({'projects': ['']}, {'role': 'alll'}, {'status': 'bad'}):
        with pytest.raises(ValueError):
            filter_rows([], **args)
    for args in ({'group_by': 'bad'}, {'group_by': 'project', 'group_sort': 'title'},
                 {'group_by': 'project', 'group_sort': 'size:down'}):
        with pytest.raises(ValueError):
            group_rows([], **args)
    with pytest.raises(ValueError):
        cloud_row({'name': 'missing'})
    with pytest.raises(ValueError):
        cloud_row({'session_id': 'tree', 'sessionId': 'tree'})
    with pytest.raises(ValueError):
        cloud_row({'id': 'x'}, origin='other')
