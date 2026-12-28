# Exporting connected Codex histories and ChatGPT pages

## Pick the source that can supply the history

| Input | Default behavior | What a full source copy holds |
|---|---|---|
| A plain positional UUID or `--session-id UUID` | Search local rollouts and the local catalog | Captured native JSONL, decoded for Zstandard |
| `--cloud-thread UUID` or an explicit `--cloud-endpoint` | Read the selected Codex app server, defaulting to a local stdio process | Reversible JSON values for the Thread returned by the server |
| `codex://threads/UUID?hostId=durable` or `https://chatgpt.com/local/UUID` | Open the corresponding ChatGPT page in a dedicated browser, unless an endpoint or account export was selected | Rendered content, marked incomplete in web mode |
| `https://chatgpt.com/s/cx_…` | Read the share in the browser | Rendered snapshot with a synthetic ID. A share key cannot locate the original private thread |
| `--cloud-json FILE` | Read a Thread or thread/read JSON response offline | Supplied Thread values, with input byte digest recorded separately |
| `--cloud-export PATH` | Read recognized histories in a ZIP, directory, JSON or JSON Lines collection | Supplied structured data. For an explicitly matched account graph, the source includes all supplied branches |
| `--cloud-html FILE` | Parse a saved, rendered UTF-8 page without executing scripts | Recognized displayed messages and activities only |

## List, filter, group and browse

Use the existing session listing for all catalogs. The default local listing
retains its original column order. Here are equivalent PowerShell and CLI
examples, followed by a connected listing and an interactive selection.

```powershell
cdx-sessions -Project @('Demo','B.C') -GroupBy project -GroupSort count:desc -Sort modified:desc -NoPager
codex-export --list-sessions --project Demo --project B.C --group-by project --group-sort count:desc --sort modified:desc --no-pager
cdx-sessions --source all --project Demo --status available --role parent --sort modified:desc --pager never
cdx-browse -Source cloud -Project Demo -Sort size:desc -NoPager
codex-export --browse --source all --group-by project --group-sort count:desc --pager never
codex-export --list-sessions --cloud-export account.zip --project Demo --json
codex-export --project Demo --project B.C --source cloud --mode thread --cloud-strict
```

- Repeat `--project` or use `--projects A B` for a union of literal names,
  project IDs or full working directories. Dots, brackets, spaces and other
  punctuation are literal. Matches ignore case unless `--case-sensitive`
  is set. A project name may occur in multiple workspaces. Use a full path
  to distinguish them and `--group-by project-path` to split groups by path.
- `--query` matches all search words. `--role parent|subagent|unknown|all`
  uses source or parent/agent metadata. Unknowns remain separate. Name casing
  and empty titles do not establish a session's role. `--status` selects all,
  available, live, archived or missing entries. Live means unarchived and
  available. A server's runtime state is in the JSON field `thread_status`.
- `--group-by project|project-path|origin|role` creates sections in Markdown.
  Choose a group order with `--group-sort count:desc`, `size:desc`,
  `modified:desc` or `project:asc`. Use `--sort` for independent row order
  inside groups. JSON stays a flat array with `group` and `group_count` when grouped.
  Unknown sizes are labeled and ordered last in both directions.
- `--source cloud` reads the connected catalog, including archived sessions
  unless a status filter restricts the search. An explicit `--cloud-export`
  supplies the offline catalog. `--source all` adds the local catalog. An ID
  that exists in both stores has distinct selectable rows with origin labels.
  `--cloud-limit` caps server enumeration before filtering, active first.
  By default there is no cap. Account exports and remote listings never
  supply a complete directory of arbitrary ChatGPT share links. List a
  specific page using `--list-sessions --cloud-thread LINK`.
- With `--no-pager` or `--pager never`, all matching sessions or groups
  are printed to normal terminal scrollback. The interactive browser still
  waits for your choice. Enter a row number, a range, or add groups to a
  basket with `+1,3` then `x`. Quit with `q`. Page controls are disabled.
  Large views can exceed your terminal's scrollback history. For unattended
  use choose `--list-sessions --json`. Browse writes prompts to stderr.
- Without `--list-sessions` or `--browse`, a project selector starts an
  **export**. Preview a wide project before selecting it. The source mode
  defaults to thread for project exports. For accelerated Markdown-only
  exports with an accompanying manifest, add `--fast --no-source-copy
  --archive-max-bytes 95000000` to a thread archive command. The exporter
  must still read and validate source data. These overrides are per invocation.

### Check the local installation first

```powershell
$link = 'codex://threads/11111111-2222-4333-8444-555555555555?hostId=durable'
codex-export --inspect-thread $link
codex-export --audit-sessions --json
```

Inspection runs separately and prints JSON. It checks the exact UUID against the local
catalog and rollout paths and counts files and bytes in matching
`codex-remote-attachments` and `generated_images` subdirectories. It opens no browser
or app server and reads no attachment bodies. A local candidate is a filename or
catalog match. Verify its identity before sharing it. The date directory,
writer locks, cache names and artwork are insufficient to establish a transcript.
An absent match leaves remote availability unknown.

A paginated catalog entry can still have a JSONL. For the native snapshot, use
`cdx-thread 'UUID'`. To read full items exposed by the connected store, try
`cdx-cloud $link -CloudEndpoint stdio --cloud-strict`. A local app server
only sees the histories available to that installation. A durable host ID is
a routing hint, never an address, access token or account binding.

### Use a connected server

Install a compatible Codex CLI for stdio. For a trusted remote app server you
control or have permission to access, install the WebSocket extra. Supply the
name of a variable already provisioned with its token. Use your actual service
URL in place of the reserved example host.

```powershell
cdx-sessions --source cloud --json
cdx-sessions --source cloud --cloud-archived --cloud-limit 20
cdx-cloud $link -CloudEndpoint stdio --cloud-strict
cdx-cloud $link -CloudEndpoint 'wss://codex.example.invalid' -CloudTokenEnv CODEX_SERVER_TOKEN --cloud-strict
codex-export --cloud-endpoint stdio --cloud-all --cloud-limit 5 --cloud-strict
codex-export --cloud-endpoint stdio --cloud-sessions-file .\thread-ids.txt --last 3
```

Lists cover the selected active or archived catalog. A batch file is UTF-8 with
one explicit ID or link per line, ignoring blank lines and lines starting with
`#`. Repeat `--cloud-thread` or use `cdx-cloud` with multiple IDs. The same UUID
reached via both durable and /local links is acquired once on a given route.
The existing `--sessions-file` also accepts mixed local paths, UUIDs and
explicit supported links. A hosted link in a batch can open a browser, so
only run trusted lists. A local Codex deep link with an absent or local
host ID resolves as native JSONL when used as a positional or session ID
without a connected override. For Bash and zsh,
pass the CLI flags `--cloud-endpoint`, `--cloud-profile`, `--cloud-timeout` and
`--cloud-token-env` directly.

The client reads metadata before and after ascending turn pages, requests
`itemsView=full`, pages through items when needed and resolves deferred output.
It verifies identities, cursor progress and provided counts. Unsupported older
servers can return a legacy includeTurns response. The exporter never requests
a resume, new turn, archive or migration. The Codex executable itself can run
its normal initialization and maintain its own files when started over stdio.
Use an existing authorized endpoint or offline data if that is undesirable.

`--cloud-strict` (also `--require-full-history`) requires exhausted server pages,
unchanged available revision timestamps, no observed activity and no empty
turns. It rejects web, offline, legacy includeTurns fallback and mixed local
inputs. It checks acquisition before applying any requested excerpt. It cannot
prove an atomic read, recover deleted history or detect every change within
the timestamp resolution. Default mode warns on observed activity.

The default timeout is 60 seconds per server request. A single RPC message is
limited to 128 MiB. A structured Thread must fit in memory. A batch stages the
normalized files before rendering. Allow adequate disk space under `--work-dir`.
When the server lacks a total, progress reports actual counts and elapsed time
until a measurable denominator exists. Subsequent bounded compression and
verification use the same progress and ETA rules as local exports.

### Capture a browser snapshot

```powershell
cdx-thread $link
cdx-cloud-web 'https://chatgpt.com/local/11111111-2222-4333-8444-555555555555' -CloudTimeout 300
cdx-cloud-web 'https://chatgpt.com/s/cx_0123456789abcdef0123456789abcdef'
codex-export --cloud-html .\saved-page.html --list-turns --json
```

Use a desktop session. Sign in inside the dedicated browser if prompted. The
default profile persists under the user's local application data directory in
`codex-exporter/browser-profile`. Choose an empty separate folder using
`--cloud-profile`. Never point this at your usual profile. The exporter tries
Chrome, Edge and Playwright Chromium in order. The browser timeout defaults
to 180 seconds. A changed page layout, account policy or unavailable share
can prevent capture. If the site refuses access, use an authorized structured
source or saved page.

The reader accepts recognized message and activity rows, tries to expand
supported transcript controls, and reconciles overlapping scroll windows.
It rejects ambiguous ordering and empty sign-in shells. Language, virtualization,
hidden content, attachments and page updates can affect coverage. Every web
result carries `scope=visible_snapshot` and `complete=false`. Inspect
`displayed_roles`, `display_controls` and `flags` in the manifest. A page
without reliably marked roles cannot be treated as a transcript.

### Import supplied histories

```powershell
codex-export --cloud-json .\thread.json --list-turns --json
codex-export --cloud-json .\thread.json --since-turn 2
codex-export --cloud-export .\account.zip --list-sessions --json
codex-export --cloud-export .\account.zip --cloud-thread $link
codex-export --cloud-export .\account.zip --cloud-all
```

To import a saved UTF-8 share file use `--shared-thread-json FILE`. The
supported projection has version 1, a title and turns with typed items.
The importer can derive stable IDs when they are missing. It labels the
result incomplete. Unsupported layouts are rejected. To recover the original
bytes from a verified full normalized source use
`codex_exporter.cloud_records.restore_shared_json(path)`. This option relies
on the supplied file and does not contact undocumented endpoints.

Account imports are structural. Recognized Codex, thread, session and UUID
JSON members are inspected in place. The reader understands individual
Threads, result/thread envelopes, arrays and named collections. Large JSON
collections use ijson. A file listing or an export viewer alone cannot
supply item history. General ChatGPT mapping graphs are excluded from
bulk listing and bulk export. An explicit matching ID can render the current
parent chain in a mapping graph. Its Codex origin is unverified. **An
unfiltered source copy of that graph retains hidden nodes and other branches**.
Use `--no-source-copy` when only the rendered view should be kept.
The account provider may change the schema or omit data. Use the official
viewer to compare coverage. Keep using `--chatgpt-export` for general
ChatGPT account conversion.

## Verify the result and recover the structured object

Cloud exports default to chronological thread mode. Source kind, item counts,
acquisition details and limitations live in `source_snapshot.cloud_source`.
The normalized JSONL contains a context header, original Thread fields,
ordered items and turn metadata. It preserves supplied JSON values. Wire
framing, original formatting, credential headers and unreturned data are
outside this representation. The SHA-256 of the normalized source covers
that representation. Acquisition time lives in the manifest so repeated
reads of identical structured input normalize consistently.

Use `--list-turns`, `--since-id`, `--since-text`, `--last`, `--turn` and the
existing message and response modes to select records. Unsupported or absent
timestamps cannot serve as reliable time anchors. Browser turn IDs are
synthetic. Excerpts intentionally omit the full thread header. Re-exporting
normalized JSONL with `--jsonl ... --mode thread` preserves the cloud label
and marks its reported origin as unverified.

After verifying the archive hashes and reconstructing the full normalized
JSONL if necessary, recover the supplied Thread using Python.

```python
import json
from pathlib import Path
from codex_exporter.cloud_records import restore_thread

thread = restore_thread(Path("normalized.jsonl"))
with Path("restored-thread.json").open("x", encoding="utf-8") as output:
    json.dump(thread, output, ensure_ascii=False, indent=2)
```

This constructs a local JSON file. It cannot write a thread back to the service.
The source can contain private prompts, paths, links, credentials, raw tool
results, and items absent from Markdown. Referenced files are never fetched.
Review outputs before sharing. Use `--redact --no-source-copy` to omit the
source and apply the existing best-effort Markdown redaction. Inspect manifests
and attachments separately.

## Installation and references

From a source checkout use `python -m pip install ".[cloud,browser]"`. For
a wheel installation, add the optional packages in the same environment.

```powershell
python -m pip install 'websockets>=15,<17' 'ijson>=3.3,<5' 'playwright>=1.49,<2'
python -m playwright install chromium
```

Chromium installation is optional if a supported desktop Chrome or Edge is
available. Base offline JSON and HTML and local stdio work without these extras.

- [OpenAI Codex app-server protocol](https://developers.openai.com/codex/app-server/)
- [OpenAI account export viewer and missing data guidance](https://help.openai.com/en/articles/7260999-exporting-your-chatgpt-history-and-data)
- [Playwright persistent browser contexts](https://playwright.dev/python/docs/api/class-browsertype#browser-type-launch-persistent-context)
