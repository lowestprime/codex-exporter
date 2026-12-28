"""Shared catalog selection for --list-sessions, --browse and project exports."""
from __future__ import annotations

import sys

from . import cloud_sources
from .session_catalog import annotate_local, cloud_row, filter_rows, group_rows
from .display import sort_rows


def add_options(ap):
    group = ap.add_argument_group('Session catalogs, project filters and grouping')
    group.add_argument('--project', action='append', metavar='NAME_PATH_OR_ID',
                       help='Exact project name, path or ID. Repeat to include several projects.')
    group.add_argument('--projects', action='extend', nargs='+', default=[], metavar='PROJECT',
                       help='One or more literal project selectors. Quote values containing spaces.')
    group.add_argument('--source', choices=['local', 'cloud', 'all'], dest='catalog_source',
                       help='Local by default. Select the connected or supplied cloud catalog, or combine both.')
    group.add_argument('--role', choices=['all', 'parent', 'subagent', 'unknown'], default='all',
                       help='Filter by session origin metadata. Unknown roles are never inferred from casing.')
    group.add_argument('--status', choices=['all', 'available', 'live', 'archived', 'missing'], default='all',
                       help='Filter the session catalog before listing, browsing or exporting a project.')
    group.add_argument('--query', metavar='WORDS', default='', help='Match all literal words in catalog metadata.')
    group.add_argument('--case-sensitive', action='store_true', help='Match literal projects and --query with exact case.')
    group.add_argument('--group-by', '--group', choices=['none', 'project', 'project-path', 'origin', 'role'],
                       default='none', help='Show separate session groups. JSON stays a flat ordered array with group metadata.')
    group.add_argument('--group-sort', metavar='FIELD[:DIR]',
                       help='Order groups by project, count, size or modified. --sort controls rows inside each group.')


def prepare(args, ap):
    args.projects = list(dict.fromkeys([*(args.project or []), *args.projects]))
    if any(not p.strip() for p in args.projects):
        ap.error('Each project selector must be nonempty.')
    args.project = args.projects[0] if args.projects else None
    if not (args.list_sessions or args.audit_sessions or args.list_cloud or args.session_id or args.session_ids
            or args.jsonl or args.latest_session or args.sessions_file or args.chatgpt_export or args.review_from):
        if any(x.startswith('--browse-') for x in sys.argv[1:]):
            args.browse = True
    if sum(map(bool, (args.browse, args.audit_sessions, args.list_sessions, args.list_cloud))) > 1:
        ap.error('Choose one session listing, browser or audit operation.')
    if args.group_sort and args.group_by == 'none':
        ap.error('--group-sort requires --group-by.')
    if args.group_by != 'none':
        if not (args.list_sessions or args.browse):
            ap.error('--group-by applies to --list-sessions or --browse.')
        group_rows([], group_by=args.group_by, group_sort=args.group_sort or 'project:asc')
    if args.browse and args.browse_status != 'all' and args.status not in ('all', args.browse_status):
        ap.error('Conflicting --status and --browse-status.')
    if args.browse and args.status == 'all':
        args.status = args.browse_status
    args.catalog_select = bool(args.list_sessions or args.browse or (args.project and not args.audit_sessions))
    args.catalog_remote = False
    args.catalog_paths = []
    if (args.query or args.case_sensitive or args.role != 'all' or args.status != 'all') and not args.catalog_select:
        ap.error('Session filters require --list-sessions, --browse or --project.')
    if not args.catalog_select:
        if args.catalog_source and not (args.session_id or args.session_ids or args.cloud_thread or args.cloud_all):
            ap.error('--source requires a session catalog, project, thread ID or link.')
        if args.catalog_source == 'local' and args.cloud_all:
            ap.error('--cloud-all requires a connected catalog.')
        if args.catalog_source == 'all':
            ap.error('Use --source all with --list-sessions, --browse or --project.')
        return
    if args.list_sessions and (args.mode or args.since or args.since_id or args.since_time or args.since_text
                               or args.since_turn or args.last_n_turns or args.response or args.turn or args.cloud_all
                               or args.message or args.from_message or args.to_message):
        ap.error('Session listing is separate from record selection and export.')
    if args.list_sessions and (args.latest_session or args.sessions_file or args.jsonl or args.list or args.list_turns
                               or args.list_responses or args.chatgpt_export or args.review_from):
        ap.error('Session listing runs separately from record listings and exports.')
    if args.browse and (args.jsonl or args.latest_session or args.sessions_file or args.cloud_thread
                        or args.cloud_json or args.cloud_html or args.shared_thread_json or args.session_id
                        or args.session_ids or args.chatgpt_export or args.review_from):
        ap.error('Browse a catalog with --source and optional --project filters, without individual files or IDs.')
    if args.browse and args.cloud_all:
        ap.error('Choose --browse or --cloud-all.')
    has_cloud = bool(args.cloud_endpoint or args.cloud_export or args.cloud_thread or args.cloud_archived
                     or args.cloud_limit is not None or args.cloud_all or args.cloud_json or args.cloud_html
                     or args.shared_thread_json or args.cloud_web or args.cloud_sessions_file
                     or any('://' in x and not x.startswith('codex://threads/') or 'hostId=durable' in x
                            for x in [*(args.session_id or []), *args.session_ids]))
    if args.catalog_source == 'local' and has_cloud:
        ap.error('Explicit local catalog conflicts with connected inputs.')
    args.catalog_source = args.catalog_source or ('cloud' if has_cloud else 'local')
    args.catalog_remote = args.catalog_source in ('cloud', 'all')
    if args.catalog_source == 'all' and (args.session_id or args.session_ids or args.cloud_thread
                                        or args.cloud_sessions_file or args.cloud_json or args.shared_thread_json or args.cloud_html):
        ap.error('Use --source all for catalogs. List individual inputs separately.')
    if args.cloud_strict and (args.list_sessions or args.catalog_source == 'all'):
        ap.error('Strict history requires only connected server exports.')
    if args.project and not args.list_sessions and (args.cloud_thread or args.cloud_json or args.cloud_html
            or args.shared_thread_json or args.cloud_sessions_file or args.session_id or args.session_ids or
            args.jsonl or args.latest_session or args.sessions_file):
        ap.error('Use --project separately from individual source selectors to avoid unrelated exports.')


def _remote_rows(args):
    from . import cloud_rpc, cloud_web
    if args.cloud_export:
        from .cloud_account import iter_threads
        wanted = {r.id for r in args.cloud_refs}
        for thread, details in iter_threads(args.cloud_export.expanduser().resolve(), wanted=wanted or None):
            yield {**cloud_row(thread, origin='account'), 'history_scope': details['scope']}
        return
    if args.cloud_json or args.cloud_html or args.shared_thread_json:
        from .cloud_records import read_shared_json
        for path in args.cloud_json or []:
            thread, _ = cloud_sources._read_json(path.expanduser())
            from .cloud_records import _summary
            _summary(thread, {})
            yield {**cloud_row(thread, origin='account'), 'history_scope': 'provided_thread'}
        for path in args.shared_thread_json or []:
            thread, info = read_shared_json(path.expanduser())
            yield {**cloud_row(thread, origin='web'), 'history_scope': info['scope']}
        for path in args.cloud_html or []:
            data = cloud_web.read_html(path.expanduser())
            yield {**cloud_row(data['thread'], origin='web'), 'history_scope': 'visible_snapshot'}
        return
    options = dict(endpoint=args.cloud_endpoint or 'stdio', token_env=args.cloud_token_env,
                   timeout=args.cloud_timeout or 60)
    if args.cloud_refs:
        done = set()
        for ref in args.cloud_refs:
            route = cloud_sources.route(ref, args)
            if (route, ref.id) in done:
                continue
            done.add((route, ref.id))
            if route == 'web':
                data = cloud_web.read_web(ref.url, profile=args.cloud_profile, timeout=args.cloud_timeout or 180)
                yield {**cloud_row(data['thread'], origin='web'), 'history_scope': 'visible_snapshot'}
            else:
                thread = cloud_rpc.read_thread(ref.id, **options)['thread']
                if thread.get('id') != ref.id:
                    raise ValueError('Server returned the wrong thread.')
                yield cloud_row(thread)
        return
    catalogs = (True,) if args.cloud_archived or args.status == 'archived' else (
        (False,) if args.status == 'live' else (False, True))
    remaining = args.cloud_limit
    for archived in catalogs:
        for thread in cloud_rpc.list_threads(**options, archived=archived, limit=remaining):
            yield cloud_row(thread, archived=archived)
            if remaining is not None:
                remaining -= 1
                if not remaining:
                    return


def catalog(args, local_provider):
    rows = []
    if args.catalog_source in ('local', 'all'):
        ids = {s.casefold() for s in args.session_id or []}
        rows.extend(annotate_local(r) for r in local_provider() if not ids or r['session_id'].casefold() in ids)
    if args.catalog_remote:
        rows.extend(_remote_rows(args))
    unique = {}
    for row in rows:
        key = (row['origin'], row['session_id'])
        if key in unique:
            raise ValueError('Duplicate session identity in one catalog. Retry after the catalog settles.')
        unique[key] = row
    return filter_rows(unique.values(), projects=args.projects, role=args.role,
                       status='all' if args.browse else args.status, query=args.query, exact_case=args.case_sensitive)


def select(args, local_provider, settings, printer, chooser, ap):
    def provider():
        for row in catalog(args, local_provider):
            yield {**row, '_selector': row['origin'] + ':' + row['session_id']}

    if args.list_sessions:
        rows = catalog(args, local_provider)
        printer(full_titles=args.full_session_titles, settings=settings, json_output=args.json_result,
                rows=rows, group_by=args.group_by, group_sort=args.group_sort or 'project:asc',
                exact_case=args.case_sensitive, expanded=args.catalog_remote or args.role != 'all'
                or args.group_by != 'none' or 'role' in (args.sort or ''))
        return False
    if args.browse:
        chosen = chooser(provider, query=args.browse_query, page_size=args.browse_page_size,
                         status=args.status, sort=args.sort or args.browse_sort, sort_order=args.sort_order,
                         no_pager=args.pager == 'never', group_by=args.group_by,
                         group_sort=args.group_sort or ('project:asc' if args.group_by != 'none' else None),
                         exact_case=args.case_sensitive)
        if not chosen:
            return False
        args.session_id = [key.partition(':')[2] for key in chosen if key.startswith('local:')]
        remote = [key.partition(':')[2] for key in chosen if not key.startswith('local:')]
        args.browse = False
        args.mode = args.mode or 'thread'
    else:
        rows = sort_rows(catalog(args, local_provider), kind='sessions', sort=args.sort, order=args.sort_order)
        if not rows:
            ap.error(f'No session records matched --project {args.projects!r}.')
        missing = [r['session_id'] for r in rows if r['missing_rollout']]
        if missing:
            print(f'WARNING: {len(missing)} project sessions are missing a rollout: ' + ', '.join(missing), file=sys.stderr)
        args.catalog_paths = [(r['path'], r['session_id']) for r in rows if r['origin'] == 'local' and r['path']]
        remote = [r['session_id'] for r in rows if r['origin'] != 'local']
        if not remote and not args.catalog_paths:
            ap.error('No exportable sessions matched this filter.')
        args.mode = args.mode or 'thread'
    args.cloud_refs = [cloud_sources.Reference(sid, 'id') for sid in remote]
    args.cloud_all = False
    args.cloud_requested = bool(remote)
    if not remote:
        args.cloud_export = None
    args.batch_title = args.project if len(args.projects) == 1 else 'selected_sessions'
    args.project = None
    return True
