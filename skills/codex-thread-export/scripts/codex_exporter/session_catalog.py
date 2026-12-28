"""Read-only session catalog adapters and literal selections shared by the CLI and browser."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import timezone
import json
import re
from typing import Any

from .display import sort_rows
from .timestamps import parse_source_timestamp

Row = dict[str, Any]
_REMOTE = ('server', 'account', 'web')
_ROLES = ('parent', 'subagent', 'unknown')
_STATUSES = ('available', 'live', 'archived', 'missing')
_PARENT_SOURCES = {'cli', 'vscode', 'exec', 'appserver'}
_CHILD_SOURCES = {'subagent', 'subagentreview', 'subagentcompact', 'subagentthreadspawn',
                  'subagentother', 'threadspawn'}


def _text(row: Mapping, *keys: str) -> str:
    for key in keys:
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ''


def _path(value: str) -> str:
    """Canonical separators for comparison only. Preserve POSIX, drive and UNC roots."""
    path = value.replace('\\', '/')
    if path[:8].casefold() == '//?/unc/':
        path = '//' + path[8:]
    elif path.startswith('//?/'):
        path = path[4:]
    if re.fullmatch('[a-zA-Z]:/+', path):
        return path[:2] + '/'
    return (path.rstrip('/') or '/') if path else ''


def _leaf(path: str) -> str:
    path = _path(path)
    return path.rsplit('/', 1)[-1] or path


def _project(row: Mapping, *, legacy_leaf: bool = False) -> dict[str, str]:
    nested = row.get('project')
    nested = nested if isinstance(nested, Mapping) else {}
    cwd = (_text(row, 'cwd', 'working_directory', 'workingDirectory', 'workspace', 'workspacePath',
                 'workspace_path', 'projectPath', 'project_path', 'rootPath', 'root_path',
                 'workspaceRoot', 'workspace_root', 'projectRoot', 'project_root')
           or _text(nested, 'path', 'rootPath', 'root_path', 'cwd'))
    pid = _text(row, 'project_id', 'projectId') or _text(nested, 'id')
    name = _text(row, 'project_name', 'projectName') or _text(nested, 'name')
    leaf, label = _leaf(cwd), _text(row, 'project')
    # Legacy discovery stored the case-folded leaf. Recover its literal spelling.
    if not name:
        name = leaf if not label or (legacy_leaf and label == leaf.casefold()) else label
    return {'cwd': cwd, 'project': name or pid, 'project_id': pid}


def _source_role(source: Any) -> str:
    # SQLite may contain a JSON-encoded source enum, including nested subAgent variants.
    if isinstance(source, str) and source.lstrip().startswith(('{', '"')):
        try:
            source = json.loads(source)
        except (ValueError, RecursionError):
            return 'unknown'
    if isinstance(source, Mapping):
        markers = [*source, _text(source, 'type', 'kind')]
    else:
        markers = [source]
    tokens = {s.strip().casefold().replace('_', '').replace('-', '') for s in markers if isinstance(s, str)}
    if tokens & _CHILD_SOURCES:
        return 'subagent'
    return 'parent' if tokens & _PARENT_SOURCES else 'unknown'


def _role(row: Mapping) -> str:
    # Thread.parentThreadId, agentNickname and agentRole are specific to spawned
    # agents. A fork or a common session tree ID alone cannot establish this.
    if _text(row, 'parent_thread_id', 'parentThreadId', 'parent_session_id', 'parentSessionId',
             'agent_nickname', 'agentNickname', 'agent_role', 'agentRole'):
        return 'subagent'
    roles = {_source_role(row.get(k)) for k in ('thread_source', 'threadSource', 'source', 'sourceKind', 'source_kind')}
    if row.get('role') in _ROLES:
        roles.add(row['role'])
    if 'subagent' in roles:
        return 'subagent'
    return 'parent' if 'parent' in roles else 'unknown'


def _modified(row: Mapping) -> tuple[float | None, str]:
    for key in ('mtime', 'updatedAt', 'updated_at', 'updatedAtMs', 'updated_at_ms', 'modified'):
        value = row.get(key)
        if key in ('updatedAtMs', 'updated_at_ms') and type(value) in (int, float):
            try:
                value /= 1000
            except OverflowError:
                continue
        stamp = parse_source_timestamp(value)
        if stamp is not None and stamp.tzinfo is not None:
            try:
                return stamp.timestamp(), stamp.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')
            except (ValueError, OSError, OverflowError):
                continue
    return None, ''


def _status(row: Mapping) -> str:
    if row.get('missing_rollout') or (row.get('origin') == 'local' and row.get('path') is None):
        return 'missing'
    return 'archived' if row.get('archived') else 'live'


def annotate_local(row: Row) -> Row:
    """Enrich a copy of a discovery row. Keep the actual local Path and source marker."""
    missing = row.get('path') is None or bool(row.get('missing_rollout'))
    result = {**row, **_project(row, legacy_leaf=True), 'origin': 'local', 'role': _role(row),
              'missing_rollout': missing, 'size_known': not missing and row.get('size') is not None}
    result['status'] = _status(result)
    # Missing SQLite rows use 0 as a sentinel, distinct from a real epoch-zero file.
    if missing and not result.get('mtime'):
        result['mtime'] = None
    mtime, modified = _modified(result)
    result['mtime'] = mtime
    result['modified'] = row.get('modified') or modified
    return result


def cloud_row(thread: Row, *, origin: str = 'server', archived: bool = False) -> Row:
    """Adapt Thread metadata without dereferencing remote paths or retaining the transcript."""
    if origin not in _REMOTE:
        raise ValueError('Cloud origin must be server, account, or web.')
    # A session tree can contain multiple thread IDs. Only thread IDs may select exports.
    sid = _text(thread, 'id', 'threadId', 'thread_id')
    if not sid:
        raise ValueError('Cloud catalog row has no thread ID.')
    title = _text(thread, 'name', 'title', 'thread_name', 'threadName')
    runtime = thread.get('status')
    mtime, modified = _modified(thread)
    is_archived = archived or thread.get('archived') in (True, 1, 'true', '1')
    return {
        **_project(thread), 'session_id': sid, 'title': title or _text(thread, 'preview'),
        'title_source': origin if title else 'preview' if _text(thread, 'preview') else 'source',
        'origin': origin, 'source': origin, 'role': _role(thread),
        'thread_status': _text(runtime, 'type') if isinstance(runtime, Mapping) else _text(thread, 'status'),
        'archived': is_archived, 'status': 'archived' if is_archived else 'live',
        'mtime': mtime, 'modified': modified, 'catalog': True, 'missing_rollout': False,
        'history_mode': _text(thread, 'history_mode', 'historyMode') or 'unknown',
        'path': None, 'db_rollout_path': '', 'compression': 'none', 'size': 0, 'size_known': False,
    }


def filter_rows(rows: Iterable[Row], *, projects: Iterable[str] = (), role: str = 'all',
                status: str = 'all', query: str = '', exact_case: bool = False) -> list[Row]:
    """OR exact project selectors, then AND role/status and all literal search words."""
    if role not in ('all', *_ROLES):
        raise ValueError('Role must be all, parent, subagent, or unknown.')
    if status not in ('all', *_STATUSES):
        raise ValueError('Status must be all, available, live, archived, or missing.')
    norm = str if exact_case else str.casefold
    if isinstance(projects, str):
        projects = (projects,)
    selectors = {norm(value) for value in projects}
    if any(not value.strip() for value in selectors):
        raise ValueError('Project selectors must not be empty.')
    paths = {_path(value) for value in selectors}
    words = norm(query).split()
    selected = []
    for row in rows:
        if role != 'all' and _role(row) != role:
            continue
        state = _status(row)
        if status == 'available':
            if state == 'missing':
                continue
        elif status == 'archived':
            if not row.get('archived'):
                continue
        elif status not in ('all', state):
            continue
        if selectors:
            meta = _project(row)
            names = (meta['project'], meta['project_id'], _leaf(meta['cwd']))
            if not any(norm(v) in selectors for v in names) and norm(_path(meta['cwd'])) not in paths:
                continue
        if words:
            haystack = norm(' '.join(str(row.get(k) or '') for k in
                            ('title', 'cwd', 'project', 'project_id', 'session_id', 'path',
                             'db_rollout_path', 'origin', 'role', 'status', 'thread_status')))
            if not all(word in haystack for word in words):
                continue
        selected.append(row)
    return selected


def group_rows(rows: Iterable[Row], *, group_by: str = 'none', group_sort: str = 'project:asc',
               exact_case: bool = False) -> list[tuple[str, list[Row]]]:
    """Sort groups by label, count, complete size or latest known modification, preserving row order."""
    if group_by == 'none':
        return [('', list(rows))]
    if group_by not in ('project', 'project-path', 'origin', 'role'):
        raise ValueError('Group by none, project, project-path, origin, or role.')
    if not re.fullmatch(r'(project|count|size|modified)(:(asc|desc))?', group_sort):
        raise ValueError('Sort groups by project, count, size, or modified with optional :asc or :desc.')
    groups: dict[str, tuple[str, list[Row]]] = {}
    for row in rows:
        if group_by == 'project-path':
            label = _path(_project(row)['cwd'])
        elif group_by == 'project':
            label = _project(row)['project']
        elif group_by == 'role':
            label = _role(row)
        else:
            label = _text(row, 'origin')
        key = label if exact_case else label.casefold()
        groups.setdefault(key, (label, []))[1].append(row)

    summaries = []
    field = group_sort.partition(':')[0]
    for label, members in groups.values():
        summary = {'project': label or None, 'count': len(members), 'members': members}
        if field == 'size':
            sizes = [row.get('size') if row.get('size_known', True) else None for row in members]
            summary['size'] = sum(sizes) if all(type(v) is int and v >= 0 for v in sizes) else None
        elif field == 'modified':
            times = (_modified(row)[0] for row in members)
            summary['mtime'] = max((value for value in times if value is not None), default=None)
        summaries.append(summary)
    ordered = sort_rows(summaries, kind='projects', sort=group_sort)
    return [(s['project'] or '(unknown)', s['members']) for s in ordered]
