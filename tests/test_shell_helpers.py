"""Real shell argument forwarding, version routing, and isolated installer checks."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
BASH = shutil.which('bash')
ZSH = shutil.which('zsh')
PWSH = os.environ.get('CODEX_TEST_PWSH') or shutil.which('pwsh')
BASH_HELPER = ROOT / 'bash' / 'codex-thread-export.sh'
PS_HELPER = ROOT / 'powershell' / 'CodexThreadExport-profile-block.v8.ps1'


def _environment(**extra):
    env = os.environ.copy()
    for key in ('CODEX_THREAD_EXPORTER', 'CODEX_EXPORT_PYTHON', 'CODEX_EXPORT_FALLBACK_SCRIPT'):
        env.pop(key, None)
    env.update(extra)
    return env


def _ps_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


@pytest.mark.skipif(not BASH, reason='Bash not installed')
@pytest.mark.parametrize('command', [
    'codex-exporter', 'cdx-help', 'cdx-sessions', 'cdx-browse', 'cdx-config', 'cdx-tokenizer',
    'cdx-cloud session', 'cdx-cloud one two --', 'cdx-sessions --source cloud', 'cdx-cloud-web session',
    'cdx-set-dir', 'cdx-set-dir "a directory"',
    'cdx-set-template', 'cdx-set-template "a template"',
    'cdx-latest', 'cdx-latest actions', 'cdx-list session',
    'cdx-responses session', 'cdx-thread session', 'cdx-thread-clip session',
    'cdx-response session', 'cdx-response-block session 2', 'cdx-turn session 2',
    'cdx-last session 2', 'cdx-live session', 'cdx-batch one two',
    'cdx-batch one two --', 'cdx-final session', 'cdx-msg session 2',
    'cdx-range session 2 3', 'cdx-since session "text:exact anchor"',
    'cdx-since-text session "exact anchor"', 'cdx-since-turn session 2',
    'cdx-since-id session exact-id', 'cdx-since-time session 2026-11-23',
    'cdx-turns session', 'cdx-project demo', 'cdx-fast session',
    'cdx-audit', 'cdx-chatgpt "some archive.zip"', 'cdx-archive-config',
])
def test_bash_helpers_preserve_custom_options_as_distinct_arguments(command):
    script = (f'source {shlex.quote(str(BASH_HELPER))}\n'
              '_codex_export_run() { printf "%s\\0" "$@"; }\n'
              + command + ' --codex-home "a path with spaces" --archive-max-bytes 123456')
    result = subprocess.run([BASH, '-eu', '-c', script], capture_output=True, check=True)
    args = result.stdout.decode().rstrip('\0').split('\0')
    assert args[-4:] == ['--codex-home', 'a path with spaces', '--archive-max-bytes', '123456']
    assert args.count('--archive-max-bytes') == 1


@pytest.mark.skipif(not BASH, reason='Bash not installed')
def test_bash_since_and_turns_keep_exact_selectors_and_occurrences():
    script = (f'source {shlex.quote(str(BASH_HELPER))}\n'
              '_codex_export_run() { printf "%s\\0" "$@"; }\n'
              'cdx-since session "text:GPU brightness; $(literal)" --since-occurrence 2')
    # The dollar expression is deliberately quoted literally, like a shell user's quoted prompt.
    script = script.replace('"text:GPU brightness; $(literal)"', "'text:GPU brightness; $(literal)'")
    result = subprocess.run([BASH, '-eu', '-c', script], capture_output=True, check=True)
    assert result.stdout.decode().rstrip('\0').split('\0') == [
        '--session-id', 'session', '--mode', 'thread', '--since',
        'text:GPU brightness; $(literal)', '--since-occurrence', '2']
    result = subprocess.run([BASH, '-eu', '-c',
                             f'source {shlex.quote(str(BASH_HELPER))}; cdx-since'],
                            capture_output=True, env=_environment())
    assert result.returncode == 2 and b'Usage:' in result.stderr


def _fake_codes(tmp_path, module_version, script_version):
    module_root = tmp_path / 'modules'
    package = module_root / 'codex_exporter'
    package.mkdir(parents=True)
    (package / '__init__.py').write_text('from .cli import __version__\n')
    (package / 'cli.py').write_text(f'__version__ = "{module_version}"\n')
    emit = 'import json, sys\nprint(json.dumps({"route": ROUTE, "args": sys.argv[1:]}))\n'
    (package / '__main__.py').write_text('ROUTE = "module"\n' + emit)
    fallback = tmp_path / 'fallback script.py'
    fallback.write_text(f'__version__ = "{script_version}"\nROUTE = "script"\n' + emit)
    return module_root, fallback


@pytest.mark.parametrize('shell', ['bash', 'powershell'])
@pytest.mark.parametrize('module_version,script_version,explicit,expected', [
    ('0.4.0', '0.3.12', False, 'module'),
    ('0.3.12', '0.4.0', False, 'script'),
    ('0.4.0', '0.4.0', False, 'module'),
    ('0.4.0', '0.3.12', True, 'script'),
])
def test_helpers_choose_upgraded_code_without_overriding_explicit_choice(
        tmp_path, shell, module_version, script_version, explicit, expected):
    if not (BASH if shell == 'bash' else PWSH):
        pytest.skip(f'{shell} not installed')
    module_root, fallback = _fake_codes(tmp_path, module_version, script_version)
    env = _environment(CODEX_EXPORT_PYTHON=sys.executable, PYTHONPATH=str(module_root))
    if explicit:
        env['CODEX_THREAD_EXPORTER'] = str(fallback)
    if shell == 'bash':
        env['CODEX_EXPORT_FALLBACK_SCRIPT'] = str(fallback)
        command = [BASH, '-eu', '-c',
                   f'source {shlex.quote(str(BASH_HELPER))}\n_codex_export_run --probe "a b"']
    else:
        command = [PWSH, '-NoProfile', '-Command',
                   f"$ErrorActionPreference='Stop'; . {_ps_quote(PS_HELPER)}; "
                   f'$script:CodexThreadExporter={_ps_quote(fallback)}; '
                   "Invoke-CodexExporterRaw -ArgumentList @('--probe','a b')"]
    result = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, check=True)
    assert json.loads(result.stdout) == {'route': expected, 'args': ['--probe', 'a b']}


@pytest.mark.skipif(not PWSH, reason='PowerShell not installed')
def test_powershell_all_helpers_forward_and_all_sources_parse():
    result = subprocess.run([PWSH, '-NoProfile', '-File',
                             str(ROOT / 'powershell' / 'Test-CodexExporterHelpers.ps1')],
                            cwd=ROOT, capture_output=True, text=True, check=True)
    assert 'PASS: base helper forwarding' in result.stdout
    assert 'PASS: overrides helper forwarding' in result.stdout
    command = ("$ErrorActionPreference='Stop'; $failed=@(); "
               "Get-ChildItem -LiteralPath . -Filter *.ps1 -Recurse | "
               "Where-Object FullName -NotMatch '[\\/]\\.venv[\\/]' | ForEach-Object { "
               "$e=$null; $t=$null; [System.Management.Automation.Language.Parser]::ParseFile("
               "$_.FullName,[ref]$t,[ref]$e)>$null; if($e.Count){ $failed += $e } }; "
               "if($failed.Count){ $failed | Out-String | Write-Error; exit 1 }")
    subprocess.run([PWSH, '-NoProfile', '-Command', command], cwd=ROOT,
                   capture_output=True, text=True, check=True)


@pytest.mark.skipif(not BASH, reason='Bash not installed')
def test_bash_installer_copies_modules_and_profile_is_idempotent(tmp_path):
    target = tmp_path / 'installed with spaces'
    profile = tmp_path / 'shell profile'
    profile.write_text('function unrelated() { :; }\n')
    args = [BASH, str(ROOT / 'bash' / 'install.sh'), '--install-dir', str(target), '--profile', str(profile)]
    env = _environment(CODEX_EXPORT_PYTHON=sys.executable)
    subprocess.run(args, cwd=tmp_path, env=env, capture_output=True, text=True, check=True)
    before = profile.read_bytes()
    subprocess.run(args, cwd=tmp_path, env=env, capture_output=True, text=True, check=True)
    assert profile.read_bytes() == before
    assert (target / 'codex_exporter' / 'browser.py').is_file()
    assert (target / 'codex_exporter' / 'cloud_sources.py').is_file()
    for module in ('session_catalog.py', 'session_commands.py'):
        assert (target / 'codex_exporter' / module).read_bytes() == (ROOT / 'codex_exporter' / module).read_bytes()
    check = (f'source {shlex.quote(str(profile))}\n'
             '_codex_export_run() { printf "%s\\0" "$@"; }\ncdx-sessions --source cloud --json')
    run = subprocess.run([BASH, '-eu', '-c', check], cwd=tmp_path, env=env, capture_output=True, check=True)
    assert run.stdout == b'--list-sessions\0--source\0cloud\0--json\0'
    result = subprocess.run([BASH, '-eu', '-c', f'source {shlex.quote(str(profile))}; _codex_export_run --version'],
                            cwd=tmp_path, env=env, capture_output=True, text=True, check=True)
    assert result.stdout.startswith('codex-export ')


@pytest.mark.skipif(not PWSH, reason='PowerShell not installed')
@pytest.mark.parametrize('initial', ['empty', 'stale'])
def test_powershell_installer_replaces_late_stale_overrides_and_is_idempotent(tmp_path, initial):
    target = tmp_path / 'installed with spaces'
    profile = tmp_path / 'profile.ps1'
    profile.write_text('' if initial == 'empty' else "function Unrelated { 'kept' }\n# CodexExporter-ArchiveOverrides (v0.3.7)\n"
                       ". 'C:\\old\\CodexExporter-ArchiveOverrides.ps1'\n")
    command = [PWSH, '-NoProfile', '-File', str(ROOT / 'Install-CodexThreadExporter.ps1'),
               '-InstallDir', str(target), '-PythonPath', sys.executable,
               '-ProfilePath', str(profile), '-AppendProfile']
    subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=True)
    before = profile.read_bytes()
    subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=True)
    assert profile.read_bytes() == before
    content = profile.read_text(encoding='utf-8-sig')
    if initial == 'stale':
        assert "function Unrelated { 'kept' }" in content
    assert 'C:\\old\\CodexExporter-ArchiveOverrides.ps1' not in content
    assert content.count('# CodexExporter-ArchiveOverrides') == 1
    assert (target / 'codex_exporter' / 'browser.py').is_file()
    assert (target / 'CodexExporter-ArchiveOverrides.ps1').is_file()
    assert (target / 'codex_exporter' / 'cloud_sources.py').is_file()
    for module in ('session_catalog.py', 'session_commands.py'):
        assert (target / 'codex_exporter' / module).read_bytes() == (ROOT / 'codex_exporter' / module).read_bytes()
    # Verify that the late loader leaves the cloud helpers reachable, and that
    # cdx-thread still accepts both archive switches and cloud options.
    check = (f"$ErrorActionPreference='Stop'; . {_ps_quote(profile)}; "
             'function Invoke-CodexExporterRaw { param([object[]]$ArgumentList); '
             'ConvertTo-Json -InputObject @($ArgumentList) -Compress }; '
             "cdx-cloud-web 'fake' -CloudProfile 'test profile'; "
             "cdx-thread 'fake' -CloudEndpoint stdio -NoArchive; "
             "cdx-sessions -Project @('A','B C') -Source All -GroupBy Project -GroupSort count:desc "
             "-Status Live -Sort modified:desc -Pager Never -CloudEndpoint stdio --role parent")
    run = subprocess.run([PWSH, '-NoProfile', '-Command', check], cwd=tmp_path,
                         capture_output=True, text=True, check=True)
    web, thread, sessions = [json.loads(line) for line in run.stdout.splitlines()]
    assert web == ['--cloud-thread', 'fake', '--cloud-web', *_THREAD, '--cloud-profile', 'test profile']
    assert thread[-3:] == ['--no-archive', '--cloud-endpoint', 'stdio']
    assert sessions == [
        '--list-sessions', '--project', 'A', '--project', 'B C', '--source', 'all', '--status', 'live',
        '--group-by', 'project', '--group-sort', 'count:desc', '--sort', 'modified:desc',
        '--pager', 'never', '--cloud-endpoint', 'stdio', '--role', 'parent']


@pytest.mark.skipif(not PWSH, reason='PowerShell not installed')
@pytest.mark.parametrize('newline', [b'\n', b'\r\n'], ids=['lf', 'crlf'])
def test_powershell_legacy_profile_migration_is_literal_and_idempotent(tmp_path, newline):
    """Exercise the CI legacy-region fixture, including its preserved trailing code."""
    target = tmp_path / 'codex exporter custom path' / 'tool'
    profile = tmp_path / 'Microsoft.PowerShell_profile.ps1'
    lines = [
        b"function Existing-ProfileFunction { 'preserved' }",
        b'# Codex Thread Exporter PowerShell helper functions',
        b"function Legacy-CodexHelper { 'replace me' }",
        b'# List all functions defined in this profile script',
        b"function Existing-TrailingFunction { 'also preserved' }",
    ]
    profile.write_bytes(newline.join(lines) + newline)
    command = [PWSH, '-NoProfile', '-File', str(ROOT / 'Install-CodexThreadExporter.ps1'),
               '-InstallDir', str(target), '-PythonPath', sys.executable,
               '-ProfilePath', str(profile), '-AppendProfile']
    subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=True)
    first = profile.read_bytes()
    assert b'Legacy-CodexHelper' not in first
    assert first.count(b'Existing-ProfileFunction') == 1
    assert first.count(b'Existing-TrailingFunction') == 1
    assert first.count(b'# >>> Codex Thread Exporter helpers >>>') == 1
    assert first.endswith(newline.join(lines[-2:]) + newline)
    backups = sorted(tmp_path.glob(profile.name + '.codex-exporter-backup-*'))
    assert len(backups) == 1

    # The first migration must produce usable helpers, not merely repair itself on rerun.
    check = ("$ErrorActionPreference='Stop'; . " + _ps_quote(profile) + '; '
             'function Invoke-CodexExporterRaw { param([object[]]$ArgumentList); '
             'ConvertTo-Json -InputObject @($ArgumentList) -Compress }; '
             "Invoke-CodexThreadExport 'synthetic-session' --since-text 'exact anchor'")
    invocation = subprocess.run([PWSH, '-NoProfile', '-Command', check], cwd=tmp_path,
                                capture_output=True, text=True, check=True)
    forwarded = json.loads(invocation.stdout)
    assert forwarded[forwarded.index('--mode') + 1] == 'thread'
    assert forwarded[forwarded.index('--since-text') + 1] == 'exact anchor'

    subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=True)
    assert profile.read_bytes() == first
    assert sorted(tmp_path.glob(profile.name + '.codex-exporter-backup-*')) == backups


@pytest.mark.skipif(not BASH, reason='Bash not installed')
@pytest.mark.parametrize('reverse', [False, True])
def test_bash_typed_since_text_accepts_unambiguous_uuid_order_and_keeps_literal_text(reverse):
    session = '11111111-2222-4333-8444-555555555555'
    prompt = 'turn:2; $(literal) "quoted" https://example.org/ Unicode 🧠'
    arguments = [prompt, session] if reverse else [session, prompt]
    script = (f'source {shlex.quote(str(BASH_HELPER))}\n'
              '_codex_export_run() { printf "%s\\0" "$@"; }\n'
              'cdx-since-text ' + ' '.join(shlex.quote(value) for value in arguments)
              + ' --since-occurrence 2 --archive-max-bytes 123456')
    result = subprocess.run([BASH, '-eu', '-c', script], capture_output=True, check=True)
    assert result.stdout.decode().rstrip('\0').split('\0') == [
        '--session-id', session, '--mode', 'thread', '--since-text', prompt,
        '--since-occurrence', '2', '--archive-max-bytes', '123456']


# Check the public helper surface across the script and the installed profile,
# which always loads the archive overrides after the base PowerShell block.
def test_shell_helper_names_match():
    overrides = ROOT / 'powershell' / 'CodexExporter-ArchiveOverrides.ps1'
    bash = set(re.findall(r'^(cdx-[\w-]+|codex-exporter)\(\)', BASH_HELPER.read_text(), re.M))
    powershell = set(re.findall(r'^function (cdx-[\w-]+|codex-exporter) \{',
                                PS_HELPER.read_text() + '\n' + overrides.read_text(), re.M))
    assert bash == powershell
    assert len(bash) == 36
    assert {'cdx-cloud', 'cdx-sessions', 'cdx-cloud-web'} <= bash


_UUID = '11111111-2222-4333-8444-555555555555'
_DEEP = f'codex://threads/{_UUID}?hostId=durable'
_HOSTED = f'https://chatgpt.com/local/{_UUID}'
_SHARE_KEY = 'cx_' + 'a' * 32
_SHARE = 'https://chatgpt.com/s/' + _SHARE_KEY
_SERVER = ['--cloud-endpoint', 'wss://codex.example.org/', '--cloud-token-env', 'CODEX_TEST_TOKEN']
_PROFILE = ['--cloud-profile', '/home/a profile', '--cloud-timeout', '12.5']
_THREAD = ['--mode', 'thread', '--tool-outputs', 'full']


@pytest.mark.parametrize('shell', [BASH, ZSH], ids=['bash', 'zsh'])
@pytest.mark.parametrize('call,expected', [
    (['cdx-cloud', _UUID], ['--cloud-thread', _UUID, *_THREAD]),
    (['cdx-cloud', _UUID, _DEEP, '--', *_SERVER, '--since-text', 'words $(literal)'],
     ['--cloud-thread', _UUID, '--cloud-thread', _DEEP, *_THREAD, *_SERVER,
      '--since-text', 'words $(literal)']),
    (['cdx-sessions', '--no-pager'], ['--list-sessions', '--no-pager']),
    (['cdx-browse', '--no-pager'], ['--browse', '--mode', 'thread', '--no-pager']),
    (['cdx-sessions', '--source', 'cloud', *_SERVER, '--json'],
     ['--list-sessions', '--source', 'cloud', *_SERVER, '--json']),
    (['cdx-sessions', '--source', 'all', '--cloud-export', 'path with spaces.zip', '--role', 'parent'],
     ['--list-sessions', '--source', 'all', '--cloud-export', 'path with spaces.zip', '--role', 'parent']),
    (['cdx-sessions', '--sort', 'modified:desc', '--pager=never', '--project', 'alpha & $(literal)',
      '--project', 'beta, test', '--group-by', 'project', '--group-sort', 'count:desc', '--case-sensitive'],
     ['--list-sessions', '--sort', 'modified:desc', '--pager=never', '--project', 'alpha & $(literal)',
      '--project', 'beta, test', '--group-by', 'project', '--group-sort', 'count:desc', '--case-sensitive']),
    (['cdx-cloud-web', _UUID, *_PROFILE], ['--cloud-thread', _UUID, '--cloud-web', *_THREAD, *_PROFILE]),
    (['cdx-cloud', _SHARE, *_PROFILE], ['--cloud-thread', _SHARE, *_THREAD, *_PROFILE]),
    (['cdx-thread', _DEEP, '--since-turn', '2'], ['--session-id', _DEEP, *_THREAD, '--since-turn', '2']),
    (['cdx-turns', _HOSTED, '--json'], ['--session-id', _HOSTED, '--list-turns', '--json']),
    (['cdx-last', _SHARE, '4'], ['--session-id', _SHARE, '--mode', 'thread', '--last-n-turns', '4']),
    *[(['cdx-since-text', source, _UUID],
       ['--session-id', source, '--mode', 'thread', '--since-text', _UUID])
      for source in (_DEEP, _HOSTED, _SHARE, _SHARE_KEY)],
])
def test_unix_shell_cloud_routing(shell, call, expected):
    if not shell:
        pytest.skip('Shell unavailable')
    script = (f'source {shlex.quote(str(BASH_HELPER))}\n'
              '_codex_export_run() { printf "%s\\0" "$@"; }\n' + shlex.join(call))
    run = subprocess.run([shell, '-eu', '-c', script], check=True, capture_output=True,
                         env=_environment(CODEX_TEST_TOKEN='do-not-expand'))
    assert run.stdout.decode().rstrip('\0').split('\0') == expected


@pytest.mark.parametrize('shell', [BASH, ZSH], ids=['bash', 'zsh'])
@pytest.mark.parametrize('command', ['cdx-cloud', 'cdx-cloud --cloud-web', 'cdx-cloud ""',
                                     'cdx-cloud-web', 'cdx-cloud-web --json', 'cdx-cloud-web one two'])
def test_unix_shell_cloud_missing_or_extra_ids_never_run(shell, command):
    if not shell:
        pytest.skip('Shell unavailable')
    script = (f'source {shlex.quote(str(BASH_HELPER))}\n'
              '_codex_export_run() { echo unexpected; }\n' + command)
    result = subprocess.run([shell, '-eu', '-c', script], capture_output=True)
    assert result.returncode == 2 and result.stderr and not result.stdout


@pytest.mark.parametrize('shell', [BASH, ZSH, PWSH], ids=['bash', 'zsh', 'powershell'])
def test_sessions_lists_real_local_and_offline_account_without_network(tmp_path, shell):
    """Both catalog sources are synthetic. No account, browser or app server is necessary."""
    if not shell:
        pytest.skip('Shell unavailable')
    home = tmp_path / 'Codex home'
    sessions = home / 'sessions' / '2026' / '01' / '01'
    sessions.mkdir(parents=True)
    local = sessions / f'rollout-2026-01-01T00-00-00-{_UUID}.jsonl'
    local_record = {'type': 'session_meta', 'timestamp': '2026-01-01T00:00:00Z',
                    'payload': {'id': _UUID, 'source': 'cli', 'cwd': str(tmp_path / 'Team Alpha')}}
    local.write_text(json.dumps(local_record) + '\n', encoding='utf-8')
    account = tmp_path / 'offline history.json'
    remote_id = '22222222-3333-4444-8555-666666666666'
    remote = {'id': remote_id, 'name': 'Synthetic connected session', 'source': 'cli',
              'cwd': str(tmp_path / 'Team Beta'),
              'turns': [{'id': 't1', 'items': [{'id': 'u1', 'type': 'userMessage',
                         'content': [{'type': 'text', 'text': 'Offline message'}]}]}]}
    account.write_text(json.dumps({'threads': [remote]}), encoding='utf-8')
    original = local.read_bytes(), account.read_bytes()
    env = _environment(CODEX_HOME=str(home), CODEX_EXPORT_PYTHON=sys.executable, PYTHONPATH=str(ROOT),
                       CODEX_EXPORT_CONFIG=str(tmp_path / 'temporary.json'), PYTHONIOENCODING='utf-8')
    if shell == PWSH:
        task = (f"$ErrorActionPreference='Stop'; . {_ps_quote(PS_HELPER)}; "
                f"cdx-sessions -Source All -CloudExport {_ps_quote(account)} -GroupBy Project "
                "-Project @('Team Alpha','Team Beta') -GroupSort count:desc -Role Parent -Status Live "
                "-CaseSensitive "
                "-Sort 'modified:desc' -NoPager -Json -NoProgress")
        command = [shell, '-NoProfile', '-NonInteractive', '-Command', task]
    else:
        task = (f'source {shlex.quote(str(BASH_HELPER))}\n'
                f'cdx-sessions --source all --cloud-export {shlex.quote(str(account))} '
                "--project 'Team Alpha' --project 'Team Beta' --group-by project --group-sort count:desc "
                '--role parent --status live --case-sensitive --sort modified:desc --pager=never --json --no-progress')
        command = [shell, '-eu', '-c', task]
    result = subprocess.run(command, cwd=tmp_path, env=env, text=True, capture_output=True, check=True,
                            encoding='utf-8', timeout=30)
    rows = json.loads(result.stdout)
    assert isinstance(rows, list) and len(rows) == 2
    assert {row['session_id'] for row in rows} == {_UUID, remote_id}
    assert {row['origin'] for row in rows} == {'local', 'account'}
    assert {(row['group'], row['group_count']) for row in rows} == {('Team Alpha', 1), ('Team Beta', 1)}
    assert (local.read_bytes(), account.read_bytes()) == original


@pytest.mark.parametrize('shell', [BASH, ZSH, PWSH], ids=['bash', 'zsh', 'powershell'])
@pytest.mark.parametrize('disable', [True, False], ids=['no-pager', 'pager-never'])
def test_unpaged_browser_exports_row_221_from_offline_cloud(tmp_path, shell, disable):
    """Suppress paging in the actual browser, select a late row, and check the resulting export."""
    if not shell:
        pytest.skip('Shell unavailable')
    home = tmp_path / 'isolated home'
    home.mkdir()
    account = tmp_path / 'offline history.json'
    threads = [
        {'id': f'11111111-2222-4333-8444-{n:012d}', 'name': f'Session {n:03d}',
         'cwd': '/work/Team Beta', 'source': 'cli',
         'turns': [{'id': 'turn-1', 'items': [
             {'id': 'u1', 'type': 'userMessage', 'content': [{'type': 'text', 'text': f'Question {n}'}]},
             {'id': 'a1', 'type': 'agentMessage', 'text': f'Answer for session {n}'}]}]}
        for n in range(1, 222)]
    account.write_text(json.dumps({'threads': threads}), encoding='utf-8')
    env = _environment(CODEX_HOME=str(home), CODEX_EXPORT_PYTHON=sys.executable, PYTHONPATH=str(ROOT),
                       CODEX_EXPORT_CONFIG=str(tmp_path / 'temporary.json'), PYTHONIOENCODING='utf-8',
                       COLUMNS='120', NO_COLOR='1')
    common = ('--no-review --no-archive --source-copy --manifest --json --no-progress '
              '--tokenizer regex --no-remember-out-dir --out-dir output')
    if shell == PWSH:
        pager = '-NoPager' if disable else '--pager never'
        task = (f"$ErrorActionPreference='Stop'; . {_ps_quote(PS_HELPER)}; "
                f'cdx-browse -Source Cloud -CloudExport {_ps_quote(account)} -Sort title:asc '
                f"-Project 'Team Beta' -Role Parent {pager} {common}")
        command = [shell, '-NoProfile', '-NonInteractive', '-Command', task]
    else:
        pager = '--no-pager' if disable else '--pager never'
        task = (f'source {shlex.quote(str(BASH_HELPER))}\n'
                f'cdx-browse --source cloud --cloud-export {shlex.quote(str(account))} --sort title:asc '
                f"--project 'Team Beta' --role parent {pager} {common}")
        command = [shell, '-eu', '-c', task]
    result = subprocess.run(command, cwd=tmp_path, env=env, text=True, capture_output=True,
                            input='221\n', encoding='utf-8', timeout=45)
    assert result.returncode == 0, result.stderr[-1500:]
    assert 'Session 221' in result.stderr and 'Page 1/' not in result.stderr
    assert 'All matches shown' in result.stderr
    exported = json.loads(result.stdout)
    if isinstance(exported, list):
        assert len(exported) == 1
        exported = exported[0]
    assert exported['source_snapshot']['cloud_source']['thread_id'] == threads[-1]['id']
    markdown = (tmp_path / exported['file']).read_text(encoding='utf-8')
    assert 'Answer for session 221' in markdown and 'Answer for session 220' not in markdown
