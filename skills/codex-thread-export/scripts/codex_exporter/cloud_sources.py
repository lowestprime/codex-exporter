"""Route explicit cloud sources to private, reversible JSONL snapshots."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sys
import tempfile
from urllib.parse import parse_qs, urlsplit

_UUID = re.compile(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', re.I)
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,199}')
_SHARE = re.compile(r'cx_[0-9a-f]{32}', re.I)


@dataclass(frozen=True)
class Reference:
    id: str
    source: str
    host: str = ''

    @property
    def url(self):
        if self.source == 'share':
            return 'https://chatgpt.com/s/' + self.id
        if not _UUID.fullmatch(self.id):
            raise ValueError('ChatGPT page access needs a UUID or an actual cx_ share link.')
        return 'https://chatgpt.com/local/' + self.id


def reference(value: str) -> Reference:
    if not isinstance(value, str) or not value or any(ord(c) <= 32 or ord(c) == 127 for c in value):
        raise ValueError('Expected a thread ID or a complete Codex or ChatGPT link.')
    if _SHARE.fullmatch(value):
        return Reference(value.lower(), 'share')
    if _ID.fullmatch(value):
        return Reference(value.lower() if _UUID.fullmatch(value) else value, 'id')
    parts = urlsplit(value)
    if parts.scheme == 'codex' and parts.netloc.lower() == 'threads':
        match = re.fullmatch(r'/([^/]+)/?', parts.path)
        params = parse_qs(parts.query, keep_blank_values=True, max_num_fields=20)
        host = params.get('hostId', [''])
        if (not match or not _UUID.fullmatch(match[1]) or len(host) != 1
                or ('hostId' in params and not _ID.fullmatch(host[0]))):
            raise ValueError('Invalid Codex thread UUID or hostId.')
        return Reference(match[1].lower(), 'deep_link', host[0])
    if parts.scheme == 'https' and parts.netloc.lower() == 'chatgpt.com':
        match = re.fullmatch(r'/(local|s)/([^/]+)/?', parts.path)
        if match:
            if match[1] == 'local' and _UUID.fullmatch(match[2]):
                return Reference(match[2].lower(), 'chatgpt')
            if match[1] == 's' and _SHARE.fullmatch(match[2]):
                return Reference(match[2].lower(), 'share')
    raise ValueError('Unsupported thread link. Use codex://threads/UUID, https://chatgpt.com/local/UUID '
                     'or https://chatgpt.com/s/cx_<32 hex digits>.')


def add_options(ap):
    g = ap.add_argument_group('Codex cloud and connected history')
    g.add_argument('--inspect-thread', metavar='ID_OR_LINK',
                   help='Check local rollout, catalog and exact-ID artifact directories without opening a browser or app server. Emits JSON.')
    g.add_argument('--cloud-thread', '--cloud', action='append', metavar='ID_OR_LINK',
                   help='Repeat for a batch. IDs use the connected app server. Hosted links open the browser unless an endpoint is selected.')
    g.add_argument('--cloud-sessions-file', type=Path, metavar='FILE',
                   help='UTF-8 list of explicit cloud IDs or links, one per line. Blank lines and # comments are ignored.')
    g.add_argument('--shared-thread-json', type=Path, action='append', metavar='FILE',
                   help='Import a saved version 1 share with typed turn items. A shared projection cannot verify private history.')
    g.add_argument('--cloud-json', type=Path, action='append', metavar='FILE',
                   help='Import a complete Thread JSON object or thread/read response offline. Repeat for a batch.')
    g.add_argument('--cloud-html', type=Path, action='append', metavar='FILE',
                   help='Import a saved rendered ChatGPT page offline. Visible snapshot only.')
    g.add_argument('--cloud-export', type=Path, metavar='ZIP_DIR_OR_JSON',
                   help='Read structurally recognized Codex histories in a supplied data export. List first or select exact thread IDs.')
    g.add_argument('--cloud-web', action='store_true', help='Use an interactive ChatGPT browser for the selected IDs. Visible snapshot only.')
    g.add_argument('--cloud-profile', type=Path, metavar='DIRECTORY', help='Dedicated persistent browser profile for ChatGPT sign-in.')
    g.add_argument('--cloud-endpoint', metavar='URL', help='Authorized app server, stdio or wss:// (ws:// only on loopback). Never inferred from hostId.')
    g.add_argument('--cloud-token-env', metavar='NAME', help='Name of the environment variable holding the server bearer token. Never pass the token itself.')
    g.add_argument('--cloud-timeout', type=float, metavar='SECONDS', help='Timeout per app-server request (60) or per browser capture (180).')
    g.add_argument('--cloud-strict', '--require-full-history', action='store_true',
                   help='Require exhausted app-server pagination, loaded items, and no observed activity or revision change. Reject browser/offline projections.')
    g.add_argument('--list-cloud', action='store_true', help='List threads in the connected server or supplied --cloud-export archive.')
    g.add_argument('--cloud-all', action='store_true', help='Export all listed server or --cloud-export threads. Use --cloud-limit to bound server enumeration.')
    g.add_argument('--cloud-archived', action='store_true', help='Select the archived server catalog instead of the active catalog.')
    g.add_argument('--cloud-limit', type=int, metavar='N', help='Maximum number of server threads to enumerate for --list-cloud or --cloud-all.')


def prepare(args, ap):
    # A plain local UUID still resolves only against local rollouts. Never send
    # those IDs to a host unless an explicit cloud source is selected.
    local, refs = [], list(args.cloud_thread or [])
    batch_file = None
    if args.sessions_file and not args.catalog_select:
        batch_file = args.sessions_file.expanduser().resolve()
        try:
            entries = [line.strip() for line in batch_file.read_text(encoding='utf-8-sig').splitlines()
                       if line.strip() and not line.lstrip().startswith('#')]
        except (OSError, UnicodeError) as exc:
            ap.error(f'Cannot read --sessions-file: {exc}')
        for value in entries:
            if '://' in value or _SHARE.fullmatch(value) or _UUID.fullmatch(value):
                args.session_ids.append(value)
            elif Path(value).expanduser().is_file():
                args.jsonl = [*(args.jsonl or []), Path(value)]
            else:
                ap.error('Session file entries must be existing files, full UUIDs or supported links.')
        args.sessions_file = None
    if args.cloud_sessions_file:
        try:
            lines = args.cloud_sessions_file.expanduser().read_text(encoding='utf-8-sig').splitlines()
        except (OSError, UnicodeError) as exc:
            ap.error(f'Cannot read --cloud-sessions-file: {exc}')
        entries = [value for line in lines if (value := line.strip()) and not value.startswith('#')]
        if not entries:
            ap.error('No cloud threads were supplied in --cloud-sessions-file.')
        refs.extend(entries)
    for sid in [*(args.session_id or []), *args.session_ids]:
        is_link = '://' in sid or _SHARE.fullmatch(sid)
        force_cloud = args.cloud_web or args.cloud_endpoint or args.cloud_export or args.catalog_source == 'cloud'
        if is_link:
            ref = reference(sid)
            if ref.source == 'deep_link' and ref.host in ('', 'local') and not force_cloud:
                local.append(ref.id)
                if not args.mode and not args.list_sessions:
                    args.mode = 'thread'
                continue
            if args.catalog_source == 'local':
                ap.error('Hosted links cannot use --source local.')
        if is_link or force_cloud:
            refs.append(sid)
        else:
            local.append(sid)
    if args.catalog_source == 'local' and (refs or args.cloud_json or args.cloud_export or args.cloud_html
                                            or args.shared_thread_json or args.cloud_endpoint or args.cloud_web):
        ap.error('Local source cannot be combined with a cloud selector.')
    args.session_id, args.session_ids = local, []
    args.cloud_refs = []
    args.cloud_paths = {}
    args.cloud_inputs = [args.cloud_sessions_file.expanduser().resolve()] if args.cloud_sessions_file else []
    if batch_file:
        args.cloud_inputs.append(batch_file)
    args.cloud_requested = bool(args.catalog_remote or refs or args.shared_thread_json or args.cloud_json or args.cloud_html or args.cloud_export
                                or args.list_cloud or args.cloud_all)
    if args.inspect_thread:
        flags = [s.partition('=')[0] for s in sys.argv[1:] if s.startswith('-')]
        if args.cloud_requested or local or any(s not in ('--inspect-thread', '--json', '--no-progress') for s in flags):
            ap.error('--inspect-thread runs separately. Only --json and --no-progress are allowed.')
        return
    if not args.cloud_requested:
        if any((args.cloud_web, args.cloud_profile, args.cloud_endpoint is not None,
                args.cloud_token_env is not None, args.cloud_strict, args.cloud_archived, args.cloud_limit is not None,
                args.cloud_timeout is not None)):
            ap.error('Cloud options require a cloud source, --list-cloud or --cloud-all.')
        return
    try:
        args.cloud_refs = list(dict.fromkeys(reference(x) for x in refs))
    except ValueError as exc:
        ap.error(str(exc))
    if args.cloud_timeout is not None and (not math.isfinite(args.cloud_timeout) or args.cloud_timeout <= 0):
        ap.error('--cloud-timeout must be a finite positive number.')
    if args.cloud_limit is not None and args.cloud_limit < 1:
        ap.error('--cloud-limit must be positive.')
    if any((args.chatgpt_export, args.chatgpt_audit, args.review_from,
            args.audit_sessions, args.diagnose_archive, args.repair_access, args.diagnose_access,
            args.set_archive_default, args.reset_config, args.show_config, args.set_default, args.set_default_out_dir,
            args.set_filename_template, args.show_archive_config, args.choose_default_out_dir, args.print_out_dir,
            args.print_filename_template, args.reset_filename_template)):
        ap.error('Use cloud inputs separately from local catalog, configuration, diagnostics, review and ChatGPT conversion commands.')
    if args.list_cloud and (args.cloud_all or refs or local or args.jsonl or args.latest_session or args.sessions_file
                            or args.list or args.list_turns or args.list_responses or args.mode or args.turn or args.last_n_turns
                            or any(x is not None for x in (args.since, args.since_text, args.since_turn, args.since_time,
                                                           args.since_id, args.response, args.message, args.from_message, args.to_message))):
        ap.error('--list-cloud is a catalog operation. Do not combine it with export or record selectors.')
    if args.cloud_all and refs:
        ap.error('Choose --cloud-all or explicit thread IDs.')
    if (args.cloud_archived or args.cloud_limit is not None) and (args.cloud_export or not (args.list_cloud or args.cloud_all or args.catalog_remote)):
        ap.error('--cloud-limit and --cloud-archived require a server listing or --cloud-all.')
    if args.cloud_endpoint is not None and not args.cloud_endpoint:
        ap.error('Empty --cloud-endpoint.')
    if args.cloud_web and (args.cloud_endpoint or args.cloud_token_env or args.cloud_all or args.list_cloud):
        ap.error('--cloud-web is for specific pages only. Server credentials and catalogs are separate.')
    if args.cloud_token_env is not None and not args.cloud_endpoint:
        ap.error('--cloud-token-env requires an explicit WebSocket --cloud-endpoint.')
    if args.cloud_html or args.cloud_json or args.cloud_export or args.shared_thread_json:
        if any((args.cloud_web, args.cloud_profile, args.cloud_endpoint, args.cloud_token_env, args.cloud_strict)):
            ap.error('Offline cloud sources cannot use live browser/server or strict server options.')
        if args.cloud_html or args.cloud_json or args.shared_thread_json:
            if args.list_cloud or args.cloud_all or args.cloud_export or refs:
                ap.error('Use --cloud-json or --cloud-html directly, separately from online sources and catalogs.')
        elif not (args.list_cloud or args.cloud_all or refs or args.catalog_remote):
            ap.error('Use --list-cloud, --cloud-all, or --cloud-thread ID with --cloud-export.')
        if any(ref.source == 'share' for ref in args.cloud_refs):
            ap.error('A share key cannot identify a private thread in an account export.')
    if args.cloud_strict and (args.list_cloud or args.cloud_web or args.jsonl or local or args.sessions_file or args.latest_session):
        ap.error('--cloud-strict requires an app-server history export.')
    # Validate the entire routing plan before opening a browser or contacting a server.
    routes = set() if args.cloud_export else {route(ref, args) for ref in args.cloud_refs}
    if args.cloud_strict and 'web' in routes:
        ap.error('Strict history cannot use a web page. Select an authorized --cloud-endpoint that serves this thread.')
    if args.cloud_token_env is not None and args.cloud_endpoint == 'stdio':
        ap.error('--cloud-token-env requires a WebSocket endpoint.')
    if args.cloud_profile and routes != {'web'}:
        ap.error('--cloud-profile applies only to interactive browser sources.')
    if args.catalog_remote and args.cloud_web and not args.cloud_refs:
        ap.error('--cloud-web requires an explicit ID or link. A browser profile is not an account catalog.')
    if not args.mode and not args.list_cloud:
        args.mode = 'thread'


def route(ref, args):
    if ref.source == 'share':
        if args.cloud_endpoint:
            raise ValueError('A cx_ link is a share key. Omit the endpoint for a visible snapshot or supply a thread ID.')
        return 'web'
    if args.cloud_endpoint:
        return 'rpc'
    if args.cloud_web or ref.source == 'chatgpt' or ref.host == 'durable':
        return 'web'
    if ref.host and ref.host != 'local':
        raise ValueError('Select the app server for this host explicitly with --cloud-endpoint. Host IDs are not server addresses.')
    return 'rpc'


def _strict_pairs(pairs):
    value = {}
    for k, v in pairs:
        if k in value:
            raise ValueError('Duplicate object key in cloud JSON.')
        value[k] = v
    return value


def _invalid_number(_):
    raise ValueError('Cloud JSON contains a non-finite number.')


def _thread_object(raw):
    for name in ('result', 'thread'):
        if not isinstance(raw, dict):
            raise ValueError('Expected a Thread or thread/read JSON object.')
        if (raw.get('error') or raw.get('truncated') or raw.get('nextCursor') is not None or raw.get('hasMore') or
                raw.get('hasMoreTurns') or raw.get('turnsNextCursor') is not None or raw.get('turnsTruncated')):
            raise ValueError('Cloud JSON contains an error or outstanding history pages.')
        if len({'turns', 'thread', 'result'} & raw.keys()) > 1:
            raise ValueError('Ambiguous cloud history envelope.')
        if name in raw and 'turns' not in raw:
            raw = raw[name]
    if not isinstance(raw, dict) or 'turns' not in raw:
        raise ValueError('No Thread with populated turns in this file. Use --cloud-export for an account ZIP or collection.')
    if raw.get('turnsNextCursor') is not None or raw.get('hasMoreTurns') or raw.get('turnsTruncated'):
        raise ValueError('Cloud thread has outstanding history pages.')
    return raw


def _read_json(path):
    data = path.read_bytes()
    thread = _thread_object(json.loads(data.decode('utf-8-sig'), object_pairs_hook=_strict_pairs, parse_constant=_invalid_number))
    return thread, {'scope': 'provided_thread', 'input_sha256': hashlib.sha256(data).hexdigest(),
                    'capture': 'structured_json', 'server_completeness_verified': False}


def _catalog_row(thread):
    def clean(s):
        return ' '.join(''.join(c for c in str(s or '') if c.isprintable()).split())
    return {'id': clean(thread.get('id')), 'title': clean(thread.get('name') or thread.get('title')),
            'updated_at': thread.get('updatedAt'), 'archived': thread.get('archived'),
            'status': clean((thread.get('status') or {}).get('type') if isinstance(thread.get('status'), dict)
                           else thread.get('status'))}


def _show(rows, args):
    if args.json_result:
        print(json.dumps({'threads': rows, 'count': len(rows)}, ensure_ascii=False))
    else:
        print('Thread ID\tStatus\tTitle')
        for row in rows:
            print(row['id'], row['status'], row['title'], sep='\t')


def acquire(args, job, reporter, work_dir):
    from . import cloud_rpc, cloud_web
    from .cloud_records import write_thread
    from .storage import work_directory_parent

    def callback(meter):
        return lambda done, detail: meter.update(done, detail=detail)

    def rpc_options():
        return dict(endpoint=args.cloud_endpoint or 'stdio', token_env=args.cloud_token_env,
                    timeout=args.cloud_timeout or 60)

    if args.list_cloud:
        if args.cloud_export:
            from .cloud_account import iter_threads
            with reporter.stage('Inspect offline Codex histories', unit='threads') as meter:
                rows = []
                for thread, _ in iter_threads(args.cloud_export.expanduser().resolve()):
                    rows.append(_catalog_row(thread))
                    meter.update(len(rows))
        else:
            with reporter.stage('List connected Codex threads', unit='threads') as meter:
                rows = [_catalog_row(t) for t in cloud_rpc.list_threads(**rpc_options(), archived=args.cloud_archived,
                        limit=args.cloud_limit, progress=callback(meter))]
        _show(rows, args)
        reporter.set_detail(f'{len(rows):,} available threads')
        return

    parent = work_directory_parent(Path.cwd(), work_dir) if work_dir else None
    directory = Path(job.enter_context(tempfile.TemporaryDirectory(prefix='codex-cloud-', dir=parent)))
    seen = set()

    def store(thread, details):
        sid = thread.get('id')
        if not isinstance(sid, str) or not _ID.fullmatch(sid) or sid in ('.', '..'):
            raise ValueError('Invalid thread ID in source. No file was published.')
        if sid in seen:
            raise ValueError('Duplicate thread identity across inputs. Export the competing snapshots separately.')
        seen.add(sid)
        path = directory / f'cloud-{len(seen):06d}.jsonl'
        info = write_thread(thread, path, provenance=details)
        # Keep acquisition time in the manifest so the same source normalizes identically.
        info['acquired_at'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
        if args.cloud_strict and (not info.get('pagination_exhausted') or info.get('updated_at_changed')
                                  or info['in_progress'] or info.get('empty_turns')
                                  or info.get('updated_at_after_read') is None or thread.get('updatedAt') is None
                                  or info['updated_at_after_read'] != thread['updatedAt']):
            raise ValueError('Strict history needs exhausted pages and a stable revision timestamp, no activity and no empty turns. Retry after it settles.')
        if info.get('in_progress') or info.get('updated_at_changed'):
            print('WARNING: This thread was active or changed during retrieval. The capture may be incomplete.', file=sys.stderr)
        if info.get('scope') == 'visible_snapshot':
            print('WARNING: Visible ChatGPT snapshot only. Server history and unshown content cannot be verified.', file=sys.stderr)
        if info.get('scope') == 'shared_projection':
            print('WARNING: Saved share projection only. Private history completeness is unverified.', file=sys.stderr)
        if info.get('scope') == 'chatgpt_mapping_current_branch':
            print('WARNING: Rendering the current branch only. The full source copy includes other supplied branches. '
                  'Codex origin is unverified.', file=sys.stderr)
        args.cloud_paths[path] = info

    if args.cloud_export:
        from .cloud_account import iter_threads
        file = args.cloud_export.expanduser().resolve()
        args.cloud_inputs.append(file)
        wanted = {r.id for r in args.cloud_refs}
        with reporter.stage('Import offline Codex histories', unit='threads') as meter:
            for thread, details in iter_threads(file, wanted=wanted or None):
                store(thread, details)
                meter.update(len(seen))
        if wanted - seen:
            raise ValueError(f'{len(wanted - seen)} requested thread(s) not found in the supplied export. Check --list-cloud.')
    for path in args.shared_thread_json or []:
        from .cloud_records import read_shared_json
        file = path.expanduser().resolve()
        args.cloud_inputs.append(file)
        with reporter.stage('Import supplied shared history', unit='files', total=1) as meter:
            store(*read_shared_json(file))
            meter.update(1)
    for files, html in ((args.cloud_json, False), (args.cloud_html, True)):
        for file in files or []:
            file = file.expanduser().resolve()
            args.cloud_inputs.append(file)
            with reporter.stage('Import displayed chat' if html else 'Import structured thread', unit='files', total=1) as meter:
                if html:
                    result = cloud_web.read_html(file)
                    store(result['thread'], result['web'])
                else:
                    store(*_read_json(file))
                meter.update(1)
    refs = [] if args.cloud_export else args.cloud_refs
    if args.cloud_all and not args.cloud_export:
        with reporter.stage('List connected Codex threads', unit='threads') as meter:
            threads = cloud_rpc.list_threads(**rpc_options(), archived=args.cloud_archived,
                                              limit=args.cloud_limit, progress=callback(meter))
            refs = [Reference(t['id'], 'id') for t in threads]
    routed = set()
    for ref in refs:
        method = route(ref, args)
        key = (method, ref.id)
        if key in routed:
            continue
        routed.add(key)
        if method == 'web':
            if args.cloud_strict:
                raise ValueError('Strict history cannot use a web page. Select an authorized --cloud-endpoint that serves this thread.')
            with reporter.stage('Read displayed ChatGPT history', unit='items', detail='Sign in in the dedicated browser if prompted') as meter:
                result = cloud_web.read_web(ref.url, profile=args.cloud_profile, timeout=args.cloud_timeout or 180,
                                            progress=callback(meter))
                store(result['thread'], result['web'])
        else:
            with reporter.stage('Read persisted Codex history', unit='turns') as meter:
                result = cloud_rpc.read_thread(ref.id, progress=callback(meter), **rpc_options())
                if result['thread'].get('id') != ref.id:
                    raise ValueError('Connected server returned an unexpected thread identity.')
                store(result['thread'], result['rpc'])
        del result
    if not args.cloud_paths:
        raise ValueError('No exportable cloud histories were found. Check the connected store or --list-cloud.')


def note(metadata):
    if not metadata or not metadata.get('cloud_source'):
        return ''
    info = metadata['cloud_source']
    if info.get('scope') == 'visible_snapshot':
        description = ('Visible ChatGPT snapshot only. The page may omit history, attachments or tool details. '
                       'The normalized JSONL represents displayed content.')
    elif info.get('scope') == 'shared_projection':
        description = 'Supplied shared snapshot only. Private history and original thread completeness are unverified.'
    elif info.get('scope') == 'chatgpt_mapping_current_branch':
        description = ('Imported account conversation, current branch only. A full source copy includes the supplied '
                       'conversation graph. Codex origin and server completeness are unverified.')
    elif info.get('scope') == 'app_server_persisted_history':
        description = ('Persisted Codex history returned by the connected app server. '
                       'The normalized JSONL preserves the supplied thread data. Retrieval is not atomic.')
    else:
        description = 'Imported Codex history. The normalized JSONL represents the supplied data. Server completeness is unverified.'
    if info.get('reimported'):
        description += ' Source scope comes from a previously exported JSONL header. It may be an excerpt.'
    if info.get('in_progress') or info.get('updated_at_changed'):
        description += ' The thread was active or changed during retrieval.'
    if metadata.get('selection'):
        description += ' This export is a selected excerpt.'
    return '> ' + description + '\n\n'


def hash_scope(metadata):
    selected = metadata.get('selection')
    if metadata.get('cloud_source'):
        return 'selected_normalized_cloud_jsonl' if selected else 'normalized_cloud_jsonl'
    return 'selected_native_jsonl' if selected else 'captured_decoded_jsonl'


def imported_header(path):
    """Recognize a normalized JSONL without trusting arbitrary provenance or reading a huge first line."""
    from .cloud_records import FORMAT
    with path.open('rb') as stream:
        first = stream.readline(1 << 20)
    if b'"cloud_source"' not in first:
        return None
    try:
        row = json.loads(first)
    except (ValueError, RecursionError):
        return None
    payload = row.get('payload') if isinstance(row, dict) and row.get('type') == 'session_meta' else None
    info = payload.get('cloud_source') if isinstance(payload, dict) else None
    if not isinstance(info, dict) or info.get('format') != FORMAT:
        return None
    sid = info.get('thread_id')
    if not isinstance(sid, str) or not _ID.fullmatch(sid) or payload.get('id') != sid:
        raise ValueError('Invalid normalized cloud source identity.')
    scope = info.get('scope')
    if scope not in ('visible_snapshot', 'app_server_persisted_history', 'chatgpt_mapping_current_branch', 'shared_projection'):
        scope = 'provided_thread'
    return {'format': FORMAT, 'scope': scope, 'thread_id': sid, 'reimported': True,
            'server_completeness_verified': False, 'in_progress': bool(info.get('in_progress')),
            'updated_at_changed': bool(info.get('updated_at_changed')),
            **({'complete': False} if scope in ('visible_snapshot', 'shared_projection') else {})}


def inspect_local(value, home):
    """Report local evidence for an exact ID. Do not infer origin from paths or cached artifacts."""
    from .modern import _linked, discover
    import os
    import stat
    ref = reference(value)
    result = {'reference_kind': ref.source, 'host_hint': ref.host or None, 'network_requested': False,
              'cloud_availability': 'unverified', 'thread_id': None, 'local_rollout': None,
              'artifact_directories': {}, 'artifact_file_contents_read': False}
    if ref.source == 'share':
        result['guidance'] = 'Share keys do not identify local rollouts. Supply a thread UUID for a local lookup.'
        return result
    if not _UUID.fullmatch(ref.id):
        raise ValueError('Local inspection requires a UUID or supported thread link.')
    result['thread_id'] = ref.id
    match = next((row for row in discover(home) if row['session_id'] == ref.id), None)
    result['indexed'] = bool(match and match.get('catalog'))
    result['history_mode'] = match.get('history_mode') if match else None
    if match and match.get('path'):
        result['local_rollout'] = {'path': str(match['path']), 'size_bytes': match['size'],
            'compression': match['compression'], 'archived': match['archived'], 'source': match['source']}
    for category in ('codex-remote-attachments', 'generated_images'):
        root = home / category
        path = root / ref.id
        try:
            if not root.is_dir() or _linked(root.lstat()) or not path.is_dir() or _linked(path.lstat()):
                continue
            pending = [path]
            count = size = skipped = 0
            while pending:
                with os.scandir(pending.pop()) as entries:
                    for entry in entries:
                        st = entry.stat(follow_symlinks=False)
                        if _linked(st):
                            skipped += 1
                        elif stat.S_ISDIR(st.st_mode):
                            pending.append(Path(entry.path))
                        elif stat.S_ISREG(st.st_mode):
                            count += 1
                            size += st.st_size
            result['artifact_directories'][category] = {
                'files': count, 'size_bytes': size, 'links_skipped': skipped}
        except OSError:
            result['artifact_directories'][category] = {'incomplete': True}
    result['guidance'] = ('A local candidate exists. Use the bare UUID for native export and verify the source.'
                          if result['local_rollout'] else
                          'No matching rollout found. Check an authorized app server, account export or rendered page.')
    if result['history_mode'] == 'paginated':
        result['guidance'] = ('For full persisted items try --cloud-thread UUID --cloud-endpoint stdio '
                              '--cloud-strict with the owning installation. Check local_rollout for native JSONL.')
    return result
