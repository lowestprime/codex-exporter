---
name: codex-thread-export
description: Export local and connected Codex sessions and displayed ChatGPT pages to Markdown with provenance, manifests, persistent destinations, batch selection, last-N turns, and Unicode-safe clipboard support.
---

Use `codex-export` when installed. Otherwise run `scripts/Export-CodexThread.py` with the same Python interpreter that contains optional `tiktoken`.

For a thread link, use `codex-export --inspect-thread LINK` to inspect local evidence.
Use a plain UUID for local rollouts. For full persisted history use
`--cloud-thread ID --cloud-endpoint stdio --cloud-strict` with the owning Codex
installation or a user-selected authorized server. Never infer a server address
from a host ID. For a supplied Thread use `--cloud-json FILE`. List recognized
account histories with `--cloud-export PATH --list-sessions`. Passing a durable
or ChatGPT link without a server opens a dedicated interactive browser.
Describe all web and saved HTML results as visible snapshots. Do not claim full
server coverage. Keep raw source copies, credentials and browser profiles private.

Use `--list-sessions --project NAME --no-pager` for exact matches, repeating
the project flag for multiple names. `--source cloud` selects the connected
catalog. `--source all` adds local sessions. Use `--group-by project` and
`--sort modified:desc` to organize results. `--browse --no-pager` still expects
interactive selection. Preview the list before a project-wide export.

Core workflows

- List active and archived sessions: `codex-export --list-sessions`
- Optional browser: `codex-export --browse --mode thread`
- Full chronological archive: `codex-export --session-id <UUID> --mode thread`
- Last N turns: add `--last-n-turns N`
- Batch: repeat `--session-id`/`--jsonl` or use `--sessions-file`
- Selected response: `--mode response --response N`
- Selected turn: `--mode turn --response N --no-ui-style`
- Reconstructed active context: add `--live-context` and always describe the result as reconstructed/approximate
- Explicit stored reasoning summaries: add `--reasoning-summaries`; never imply raw internal reasoning is exported
- Select/remember destination: `--choose-out-dir`; exact path: `--save-as`
- Public sharing: add `--redact` and inspect the generated manifest
- Schema regression: add `--report-events` or `--strict-events`

Never describe a source `…tokens truncated…` region as recovered. The exporter can only annotate the loss already present in the rollout record. Token counts are exact only for the explicitly reported encoding and exported text.
