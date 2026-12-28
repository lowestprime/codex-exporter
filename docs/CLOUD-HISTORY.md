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
cdx-cloud-list --json
cdx-cloud-list --cloud-archived --cloud-limit 20
cdx-cloud $link -CloudEndpoint stdio --cloud-strict
cdx-cloud $link -CloudEndpoint 'wss://codex.example.invalid' -CloudTokenEnv CODEX_SERVER_TOKEN --cloud-strict
codex-export --cloud-endpoint stdio --cloud-all --cloud-limit 5 --cloud-strict
codex-export --cloud-endpoint stdio --cloud-sessions-file .\thread-ids.txt --last 3
```

Lists cover the selected active or archived catalog. A batch file is UTF-8 with
one explicit ID or link per line, ignoring blank lines and lines starting with
`#`. Repeat `--cloud-thread` or use `cdx-cloud` with multiple IDs. The same UUID
reached via both durable and /local links is acquired once on a given route.
Keep the existing `--sessions-file` for local files and UUIDs. For Bash and zsh,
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
codex-export --cloud-export .\account.zip --list-cloud --json
codex-export --cloud-export .\account.zip --cloud-thread $link
codex-export --cloud-export .\account.zip --cloud-all
```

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
