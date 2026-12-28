#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import ctypes
import copy
import hashlib
import importlib.metadata as importlib_metadata
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None


__version__ = "0.6.0"

SCRIPT_DIR = Path(__file__).resolve().parent
FALLBACK_OUT_DIR = SCRIPT_DIR / "codex-thread-exports"
LOCAL_TZ_ENV = "CODEX_EXPORT_TZ"
DEFAULT_TOKEN_ENCODING = os.environ.get("CODEX_EXPORT_TOKEN_ENCODING", "cl100k_base")
DEFAULT_FILENAME_TEMPLATE = "codex_{title}_{mode}_{stamp}{session_short_part}{counts}.md"
DEFAULT_STABLE_FILENAME_TEMPLATE = "codex_{title}_{mode}{session_short_part}{counts}.md"
SOURCE_TRUNCATION_RE = re.compile(r"…(?P<count>[0-9,]+)\s+tokens truncated…", re.IGNORECASE)

_TOKEN_ENCODER: Any = None
_TOKEN_INFO: dict[str, Any] = {
    "method": "regex_estimate",
    "encoding": "none",
    "library": "builtin",
    "version": "",
    "exact_for_encoding": False,
    "error": "not configured",
}
_SOURCE_TRUNCATION_POLICY = "annotate"
_RUNTIME_AUDIT: dict[str, Any] = {}
_LARGE_TEXT_METRIC_CACHE: dict[int, tuple[str, int, int]] = {}


def reset_runtime_audit() -> None:
    global _RUNTIME_AUDIT, _LARGE_TEXT_METRIC_CACHE
    _LARGE_TEXT_METRIC_CACHE = {}
    _RUNTIME_AUDIT = {
        "cleaned": Counter(),
        "summarized": Counter(),
        "redacted": Counter(),
        "source_truncation_markers": 0,
        "source_truncation_tokens_reported": 0,
    }


def audit_increment(bucket: str, key: str, amount: int = 1) -> None:
    target = _RUNTIME_AUDIT.setdefault(bucket, Counter())
    if isinstance(target, Counter):
        target[key] += amount


reset_runtime_audit()


def configure_utf8_standard_streams() -> None:
    """Use deterministic UTF-8 for CLI output, including Windows pipes."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(encoding="utf-8", errors="strict")
        except (AttributeError, OSError, ValueError):
            pass


def config_path() -> Path:
    override = os.environ.get("CODEX_EXPORT_CONFIG")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "codex-exporter" / "config.json"


def load_config() -> dict[str, Any]:
    path = config_path()
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        raise RuntimeError(f"Invalid exporter config {path}: {exc}") from exc


def save_config(config: dict[str, Any]) -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(config, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        try:
            Path(tmp_name).unlink(missing_ok=True)
        except Exception:
            pass


def configured_out_dir(config: dict[str, Any] | None = None) -> Path:
    config = config if config is not None else load_config()
    value = os.environ.get("CODEX_THREAD_EXPORT_DIR") or config.get("last_out_dir")
    return Path(value).expanduser() if value else FALLBACK_OUT_DIR


def choose_directory(initial: Path) -> Path | None:
    try:
        import tkinter as tk
        from tkinter import filedialog
    except Exception as exc:
        raise RuntimeError("Native folder selection requires the standard-library tkinter module.") from exc
    root = tk.Tk()
    root.withdraw()
    try:
        root.attributes("-topmost", True)
    except Exception:
        pass
    try:
        selected = filedialog.askdirectory(
            parent=root,
            title="Choose Codex export folder",
            initialdir=str(initial if initial.exists() else Path.home()),
            mustexist=False,
        )
    finally:
        root.destroy()
    return Path(selected) if selected else None


def choose_save_file(initial_dir: Path, initial_name: str) -> Path | None:
    try:
        import tkinter as tk
        from tkinter import filedialog
    except Exception as exc:
        raise RuntimeError("Native Save As selection requires the standard-library tkinter module.") from exc
    root = tk.Tk()
    root.withdraw()
    try:
        root.attributes("-topmost", True)
    except Exception:
        pass
    try:
        selected = filedialog.asksaveasfilename(
            parent=root,
            title="Save Codex export as",
            initialdir=str(initial_dir if initial_dir.exists() else Path.home()),
            initialfile=initial_name,
            defaultextension=".md",
            filetypes=(("Markdown", "*.md"), ("All files", "*.*")),
        )
    finally:
        root.destroy()
    return Path(selected) if selected else None


def open_in_file_manager(path: Path, *, select: bool = False) -> None:
    target = path.resolve()
    if sys.platform == "win32":
        args = ["explorer.exe"]
        if select and target.is_file():
            args.append(f"/select,{target}")
        else:
            args.append(str(target if target.is_dir() else target.parent))
        subprocess.Popen(args)
    elif sys.platform == "darwin":
        args = ["open"]
        if select and target.is_file():
            args.append("-R")
        args.append(str(target))
        subprocess.Popen(args)
    else:
        subprocess.Popen(["xdg-open", str(target if target.is_dir() else target.parent)])


def configure_token_counter(*, encoding: str, mode: str = "auto", require: bool = False) -> dict[str, Any]:
    global _TOKEN_ENCODER, _TOKEN_INFO
    _TOKEN_ENCODER = None
    if mode == "regex":
        _TOKEN_INFO = {
            "method": "regex_estimate",
            "encoding": "none",
            "library": "builtin",
            "version": "",
            "exact_for_encoding": False,
            "special_token_policy": "ordinary_text",
            "error": "forced by --tokenizer regex",
        }
        return dict(_TOKEN_INFO)
    try:
        import tiktoken  # type: ignore
        enc = tiktoken.get_encoding(encoding)
        _TOKEN_ENCODER = enc
        try:
            version = importlib_metadata.version("tiktoken")
        except Exception:
            version = "unknown"
        _TOKEN_INFO = {
            "method": "tiktoken",
            "encoding": enc.name,
            "library": "tiktoken",
            "version": version,
            "exact_for_encoding": True,
            "special_token_policy": "ordinary_text; disallowed_special=()",
            "error": "",
        }
    except Exception as exc:
        _TOKEN_INFO = {
            "method": "regex_estimate",
            "encoding": "none",
            "requested_encoding": encoding,
            "library": "builtin",
            "version": "",
            "exact_for_encoding": False,
            "special_token_policy": "ordinary_text",
            "error": f"{type(exc).__name__}: {exc}",
        }
        if require or mode == "tiktoken":
            raise RuntimeError(
                f"tiktoken encoding {encoding!r} is required but unavailable in {sys.executable}: {exc}"
            ) from exc
    return dict(_TOKEN_INFO)


def token_counter_info() -> dict[str, Any]:
    return dict(_TOKEN_INFO)


def token_field_label() -> str:
    info = token_counter_info()
    return f"tokens ({info['encoding']})" if info.get("exact_for_encoding") else "estimated tokens (regex)"


def escape_invalid_json_string_backslashes(line: str) -> tuple[str, int]:
    """Escape only invalid backslashes occurring inside JSON strings.

    This repairs a known Codex rollout corruption class where command output embeds
    a Windows path such as ``X:\\project`` with a single JSON backslash. It does
    not guess missing braces, concatenate records, or otherwise alter valid JSON.
    """
    out: list[str] = []
    in_string = False
    repairs = 0
    i = 0
    simple = {'"', "\\", "/", "b", "f", "n", "r", "t"}
    while i < len(line):
        ch = line[i]
        if not in_string:
            out.append(ch)
            if ch == '"':
                in_string = True
            i += 1
            continue
        if ch == '"':
            out.append(ch)
            in_string = False
            i += 1
            continue
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= len(line):
            out.append("\\\\")
            repairs += 1
            i += 1
            continue
        nxt = line[i + 1]
        if nxt in simple:
            out.extend((ch, nxt))
            i += 2
            continue
        if nxt == "u" and i + 5 < len(line) and re.fullmatch(r"[0-9A-Fa-f]{4}", line[i + 2 : i + 6]):
            out.extend(line[i : i + 6])
            i += 6
            continue
        out.append("\\\\")
        repairs += 1
        i += 1
    return "".join(out), repairs


def parse_jsonl_line(line: str) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    try:
        value = json.loads(line)
        return (value if isinstance(value, dict) else None), {"status": "exact", "repairs": 0}
    except json.JSONDecodeError as first:
        repaired, repairs = escape_invalid_json_string_backslashes(line)
        if repairs:
            try:
                value = json.loads(repaired)
                if isinstance(value, dict):
                    return value, {"status": "repaired_invalid_escape", "repairs": repairs, "original_error": str(first)}
            except json.JSONDecodeError as second:
                return None, {"status": "error", "repairs": repairs, "error": str(second), "original_error": str(first)}
        try:
            value = json.loads(line, strict=False)
            if isinstance(value, dict):
                return value, {"status": "repaired_control_character", "repairs": 1, "original_error": str(first)}
        except Exception as second:
            return None, {"status": "error", "repairs": 0, "error": str(second), "original_error": str(first)}
    except Exception as exc:
        return None, {"status": "error", "repairs": 0, "error": f"{type(exc).__name__}: {exc}"}


def process_source_truncation_markers(text: str) -> str:
    matches = list(SOURCE_TRUNCATION_RE.finditer(text))
    if not matches:
        return text
    _RUNTIME_AUDIT["source_truncation_markers"] = int(_RUNTIME_AUDIT.get("source_truncation_markers", 0)) + len(matches)
    total = sum(int(m.group("count").replace(",", "")) for m in matches)
    _RUNTIME_AUDIT["source_truncation_tokens_reported"] = int(_RUNTIME_AUDIT.get("source_truncation_tokens_reported", 0)) + total
    if _SOURCE_TRUNCATION_POLICY == "error":
        raise RuntimeError(f"Source JSONL contains {len(matches)} Codex runtime truncation marker(s), reporting {total:,} omitted tokens.")
    if _SOURCE_TRUNCATION_POLICY == "preserve":
        return text
    def repl(match: re.Match[str]) -> str:
        count = match.group("count")
        return f"[SOURCE TOOL OUTPUT TRUNCATED BY CODEX BEFORE EXPORT: {count} tokens omitted; not recoverable from this rollout record]"
    return SOURCE_TRUNCATION_RE.sub(repl, text)


# Build credential signatures from fragments so repository scanners do not
# mistake the detector definitions themselves for live credentials.
_OPENAI_KEY_PREFIX = "s" + "k-"
_GITHUB_PAT_PREFIX = "github" + "_pat_"
_GITHUB_CLASSIC_PREFIX = "g" + "h"

SECRET_PATTERNS = [
    (re.compile(re.escape(_OPENAI_KEY_PREFIX) + r"[A-Za-z0-9_\-]{20,}"), "[REDACTED_OPENAI_KEY]"),
    (re.compile(re.escape(_GITHUB_PAT_PREFIX) + r"[A-Za-z0-9_]{20,}"), "[REDACTED_GITHUB_PAT]"),
    (re.compile(re.escape(_GITHUB_CLASSIC_PREFIX) + r"[pousr]_[A-Za-z0-9_]{20,}"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{20,}"), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"(?i)(password|passwd|token|secret|api[_-]?key)(\s*[:=]\s*)([^\s'\";]+)"), r"\1\2[REDACTED]"),
    (re.compile(r"(?i)(cloudflare[_-]?tunnel[_-]?token)(\s*[:=]\s*)([^\s'\";]+)"), r"\1\2[REDACTED]"),
]

DATA_URI_PATTERN = re.compile(
    r"data:(?P<mime>image|audio|video|application|font)/[A-Za-z0-9.+_-]+;base64,(?P<data>[A-Za-z0-9+/=\r\n_-]{512,})",
    re.IGNORECASE,
)
MARKDOWN_DATA_IMAGE_PATTERN = re.compile(
    r"!\[(?P<alt>[^\]]*)\]\(\s*data:image/[A-Za-z0-9.+_-]+;base64,[A-Za-z0-9+/=\r\n_-]{512,}\s*\)",
    re.IGNORECASE,
)
HTML_DATA_SRC_PATTERN = re.compile(
    r"""(?P<prefix>\bsrc\s*=\s*["'])data:(?P<mime>image|audio|video|application|font)/[A-Za-z0-9.+_-]+;base64,[A-Za-z0-9+/=\r\n_-]{512,}(?P<suffix>["'])""",
    re.IGNORECASE,
)
BASE64_BLOB_PATTERN = re.compile(
    r"(?<![A-Za-z0-9+/=_-])(?:[A-Za-z0-9+/]{2048,}={0,2}|[A-Za-z0-9_-]{2048,}={0,2})(?![A-Za-z0-9+/=_-])"
)
HEX_BLOB_PATTERN = re.compile(r"(?<![A-Fa-f0-9])(?:[A-Fa-f0-9]{4096,})(?![A-Fa-f0-9])")
OSC_PATTERN = re.compile(r"\x1B\][^\x07\x1B]*(?:\x07|\x1B\\)")
ANSI_PATTERN = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
CONTROL_PATTERN = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]")

IMAGEISH_TYPES = {
    "image",
    "input_image",
    "output_image",
    "screenshot",
    "computer_screenshot",
    "image_url",
    "file_image",
}

MESSAGE_TYPES = {"message", "user_message", "assistant_message", "agent_message", "system_message"}
ACTION_HINTS = (
    "tool",
    "function",
    "shell",
    "command",
    "exec",
    "apply_patch",
    "patch",
    "edit",
    "write_stdin",
    "call",
    "local_shell",
    "browser",
)
NOISY_TYPE_HINTS = (
    "token_count",
    "turn_context",
    "session_meta",
    "reasoning",
    "delta",
    "rate_limits",
)


@dataclass
class Record:
    kind: str                 # message | action | note
    role: str                 # user | assistant | tool | system
    text: str
    timestamp: str = ""
    source_type: str = ""
    seq: int = 0
    command_key: str = ""
    output_key: str = ""
    source_seqs: tuple[int, ...] = ()
    item_ids: tuple[str, ...] = ()
    call_id: str = ''
    turn_id: str = ''
    source_kind: str = ''

    def __post_init__(self) -> None:
        # Keep every native line behind merged call/output cards and duplicates.
        if not self.source_seqs and self.seq > 0:
            self.source_seqs = (self.seq,)
        if self.kind == 'message' and self.role == 'user':
            from codex_exporter.selection import is_injected_context, is_internal_service_context
            if (is_internal_service_context(self.text) or
                    (self.source_type.casefold() not in ('user_message', 'usermessage')
                     and is_injected_context(self.text))):
                self.kind, self.role, self.source_type = 'note', 'system', 'injected_context'


def same_record_occurrence(previous: Record, current: Record, *, require_identity: bool = False) -> bool:
    """Recognize mirrors without conflating repeated commands or messages.

    Different explicit IDs always remain distinct. ID-less compatibility is
    limited to adjacent cross-schema surfaces, never same-schema repetitions.
    """
    if (previous.kind, previous.role, previous.text) != (current.kind, current.role, current.text):
        return False
    if previous.turn_id and current.turn_id and previous.turn_id != current.turn_id:
        return False
    if previous.call_id and current.call_id and previous.call_id != current.call_id:
        return False
    if previous.item_ids and current.item_ids and set(previous.item_ids).isdisjoint(current.item_ids):
        return False
    same_identity = bool((previous.call_id and previous.call_id == current.call_id) or
                         set(previous.item_ids).intersection(current.item_ids))
    return same_identity or (not require_identity and previous.source_kind != current.source_kind)


def merge_record_provenance(target: Record, source: Record) -> None:
    target.source_seqs = tuple(sorted(set(target.source_seqs + source.source_seqs)))
    target.item_ids = tuple(dict.fromkeys((*target.item_ids, *source.item_ids)))
    target.call_id = target.call_id or source.call_id
    target.turn_id = target.turn_id or source.turn_id


def cp437_cp1252_mojibake_repair(text: str) -> str:
    """Repair already-corrupted clip.exe-style mojibake such as IÆll -> I’ll."""
    if not any(ch in text for ch in "ÆæôöâäÖÜ"):
        return text
    out: list[str] = []
    repaired = 0
    for ch in text:
        code = ord(ch)
        if 0x80 <= code <= 0xFF:
            try:
                decoded = bytes([code]).decode("cp1252")
                out.append(decoded)
                if decoded != ch:
                    repaired += 1
                continue
            except UnicodeDecodeError:
                pass
        out.append(ch)
    if repaired:
        audit_increment("cleaned", "mojibake_codepoint_repair", repaired)
    return "".join(out)


def redact(text: str, enabled: bool) -> str:
    if not enabled:
        return text
    for index, (pattern, replacement) in enumerate(SECRET_PATTERNS, 1):
        text, count = pattern.subn(replacement, text)
        if count:
            audit_increment("redacted", f"pattern_{index}", count)
    return text


def bytes_from_base64_len(chars: int) -> int:
    return int(chars * 3 / 4)


def summarize_blob(label: str, raw: str, extra: str = "") -> str:
    chars = len(raw)
    approx = bytes_from_base64_len(chars) if "base64" in label.lower() else chars
    digest = hashlib.sha256(raw[:2_000_000].encode("utf-8", errors="ignore")).hexdigest()[:16]
    suffix = f"; {extra}" if extra else ""
    return f"[{label} omitted: {chars:,} characters, ~{approx:,} bytes, sha256-prefix={digest}{suffix}]"


def strip_hogs(
    text: str,
    *,
    enabled: bool = True,
    max_line_chars: int = 20_000,
    max_repeated_lines: int = 25,
) -> str:
    if not enabled or not text:
        return text or ""

    # Remove OSC/title-control sequences before stripping ESC/BEL. Otherwise
    # Windows/Next terminal title updates can leave visible residues such as
    # ``0;npm0;npm run dev`` in exported output.
    text, count = OSC_PATTERN.subn("", text)
    if count: audit_increment("cleaned", "osc_sequence", count)
    text, count = ANSI_PATTERN.subn("", text)
    if count: audit_increment("cleaned", "ansi_sequence", count)
    text, count = CONTROL_PATTERN.subn("", text)
    if count: audit_increment("cleaned", "control_character", count)
    text, count = re.subn(r"(?m)^0;[^\n]*(?:\n|$)", "", text)
    if count: audit_increment("cleaned", "terminal_title_residue", count)

    def repl_markdown_img(match: re.Match[str]) -> str:
        alt = match.group("alt") or "image"
        return f"![{alt}]([base64 image omitted])"

    def repl_html_src(match: re.Match[str]) -> str:
        return f"{match.group('prefix')}[base64 {match.group('mime')} omitted]{match.group('suffix')}"

    def repl_data_uri(match: re.Match[str]) -> str:
        return summarize_blob(f"data:{match.group('mime')} base64 payload", match.group("data"))

    def repl_base64(match: re.Match[str]) -> str:
        blob = re.sub(r"\s+", "", match.group(0))
        try:
            padded = blob + ("=" * ((4 - len(blob) % 4) % 4))
            base64.b64decode(padded, validate=False)
        except Exception:
            return match.group(0)
        return summarize_blob("base64 blob", blob)

    text, count = MARKDOWN_DATA_IMAGE_PATTERN.subn(repl_markdown_img, text)
    if count: audit_increment("cleaned", "markdown_data_image", count)
    text, count = HTML_DATA_SRC_PATTERN.subn(repl_html_src, text)
    if count: audit_increment("cleaned", "html_data_src", count)
    text, count = DATA_URI_PATTERN.subn(repl_data_uri, text)
    if count: audit_increment("cleaned", "data_uri", count)
    text, count = BASE64_BLOB_PATTERN.subn(repl_base64, text)
    if count: audit_increment("cleaned", "base64_candidate", count)
    text, count = HEX_BLOB_PATTERN.subn(lambda m: summarize_blob("hex blob", m.group(0)), text)
    if count: audit_increment("cleaned", "hex_blob", count)

    lines = text.splitlines()
    compacted: list[str] = []
    prev: str | None = None
    repeat_count = 0

    for line in lines:
        if len(line) > max_line_chars:
            audit_increment("cleaned", "overlong_line", 1)
            digest = hashlib.sha256(line.encode("utf-8", errors="ignore")).hexdigest()[:16]
            head = line[:1200].rstrip()
            tail = line[-1200:].lstrip()
            line = f"{head}\n[single overlong line truncated: {len(line):,} characters, sha256-prefix={digest}]\n{tail}"

        if line == prev:
            repeat_count += 1
            if repeat_count == max_repeated_lines + 1:
                audit_increment("cleaned", "repeated_line_run", 1)
                compacted.append(f"[repeated identical line omitted after {max_repeated_lines:,} repeats]")
            elif repeat_count > max_repeated_lines:
                continue
            else:
                compacted.append(line)
        else:
            prev = line
            repeat_count = 1
            compacted.append(line)

    return "\n".join(compacted).strip()


def safe_slug(text: str, max_len: int = 80) -> str:
    text = text.strip().lower()
    text = re.sub(r"[^\w\s.-]+", "", text, flags=re.UNICODE)
    text = re.sub(r"\s+", "_", text)
    text = re.sub(r"_+", "_", text).strip("._- ")
    return (text or "codex_thread")[:max_len].strip("._- ")


def safe_export_filename(name: str, *, max_len: int = 220) -> str:
    """Turn a formatted export name into one portable, Windows-safe basename.

    Windows treats both slash forms, colon and other reserved characters as
    path syntax; path-bearing user prompt titles must never become directories.
    """
    stem = str(name)
    if stem.lower().endswith('.md'):
        stem = stem[:-3]
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', stem)
    stem = re.sub(r'\s+', '_', stem).strip(' ._')
    stem = re.sub(r'_+', '_', stem)
    if not stem:
        stem = 'codex_thread'
    # Windows device names are invalid even when followed by an extension.
    if re.fullmatch(r'(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])', stem.split('.')[0]):
        stem = '_' + stem
    stem = stem[:max_len - 3].rstrip(' ._') or 'codex_thread'
    return stem + '.md'


def _abbrev_tz(name: str) -> str:
    """Compress full Windows tz names like ``Pacific Daylight Time`` to ``PDT``.

    Already-short forms like ``PDT`` and ``UTC+02:00`` pass through. Used to
    keep filenames safe across platforms (Windows ``%Z`` returns the full
    locale name; Linux/macOS return the abbreviation).
    """
    s = (name or "").strip()
    if not s:
        return ""
    if " " in s:
        words = [w for w in re.split(r"\s+", s) if w]
        # Map "Pacific Daylight Time" -> "PDT"; otherwise keep the joined words.
        if len(words) >= 2 and all(w[0].isalpha() for w in words):
            return "".join(w[0] for w in words).upper()
        return "".join(words)
    return s


def export_stamp() -> str:
    """Render the timestamp suffix used in output filenames.

    Resolution order:
      1. ``CODEX_EXPORT_TZ`` env var (any IANA tz, e.g. ``America/Los_Angeles``)
      2. The system local timezone
      3. Naive local time (last resort)

    Format is preserved across versions: ``WED_04292026_060940_PM-PDT``.
    """
    tz_name = os.environ.get(LOCAL_TZ_ENV, "").strip()
    now: datetime
    if ZoneInfo and tz_name:
        try:
            now = datetime.now(ZoneInfo(tz_name))
        except Exception:
            now = datetime.now().astimezone()
    else:
        try:
            now = datetime.now().astimezone()
        except Exception:
            now = datetime.now()
    head = now.strftime("%a_%m%d%Y_%I%M%S_%p").upper()
    tz = _abbrev_tz(now.strftime("%Z"))
    return f"{head}-{tz}" if tz else head


# Back-compat alias for callers that still import the old name.
pacific_stamp = export_stamp


def open_rollout_text(path: Path):
    """Open ordinary or Zstandard cold Codex rollout files without extraction."""
    if path.name.lower().endswith('.jsonl.zst'):
        try:
            import zstandard as zstd
        except ImportError as exc:
            raise RuntimeError('Compressed Codex rollouts require: py -3.13 -m pip install zstandard') from exc
        return zstd.open(path, mode='rt', encoding='utf-8', errors='replace')
    return path.open('r', encoding='utf-8', errors='replace')


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def session_roots() -> list[Path]:
    home = codex_home()
    return [p for p in (home / "sessions", home / "archived_sessions") if p.exists()]


SESSION_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)


def all_session_files() -> list[Path]:
    from codex_exporter.modern import iter_rollouts
    return [path for root in session_roots() for path, _ in iter_rollouts(root)]


def parse_session_id_from_name(path: Path) -> str:
    m = SESSION_ID_RE.search(path.name)
    return m.group(0) if m else ""


def latest_session_file() -> Path:
    from codex_exporter.modern import discover
    candidates = [r for r in discover(codex_home()) if r['path'] is not None]
    if not candidates:
        raise FileNotFoundError(f"No Codex session JSONL files found under {codex_home()}")
    return candidates[0]['path']


def find_session_file(session_id: str, *, catalog=None) -> Path:
    """Resolve by filename or SQLite catalog; never scan entire multi-GB files for a UUID."""
    from codex_exporter.modern import discover
    match = session_id.lower().strip()
    if not SESSION_ID_RE.fullmatch(match):
        raise ValueError(f"Invalid session UUID: {session_id}")
    for row in (catalog if catalog is not None else discover(codex_home())):
        if row['session_id'] == match:
            if row['path'] is None:
                raise FileNotFoundError(
                    f"Thread {match} remains indexed in SQLite but its rollout JSONL is missing. "
                    "Try --inspect-thread UUID, or --cloud-thread UUID --cloud-endpoint stdio for a connected history."
                )
            return row['path']
    raise FileNotFoundError(f"No local Codex JSONL transcript found for session: {session_id}")


def maybe_json(value: Any) -> Any:
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not ((s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]"))):
        return None
    try:
        return json.loads(s)
    except Exception:
        return None


def as_string(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(as_string(v) for v in value if as_string(v)).strip()
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, indent=2)
    return str(value)


def image_placeholder(value: dict[str, Any]) -> str:
    mime = value.get("mime_type") or value.get("mime") or value.get("media_type") or "image"
    detail = value.get("detail") or value.get("quality") or ""
    url = value.get("url") or value.get("image_url") or ""
    if isinstance(url, dict):
        url = url.get("url") or ""
    if isinstance(url, str) and url.startswith("data:"):
        return f"[{mime} content part omitted: embedded base64 image/data URI]"
    suffix = f", detail={detail}" if detail else ""
    if url:
        return f"[{mime} content part omitted: url/reference present{suffix}]"
    return f"[{mime} content part omitted{suffix}]"


def extract_text_parts(
    value: Any,
    *,
    strip: bool,
    max_line_chars: int,
    max_repeated_lines: int,
    depth: int = 0,
    json_aware: bool = False,
) -> list[str]:
    if value is None or depth > 14:
        return []

    if isinstance(value, str):
        if json_aware:
            parsed = maybe_json(value)
            if parsed is not None:
                return extract_text_parts(
                    parsed,
                    strip=strip,
                    max_line_chars=max_line_chars,
                    max_repeated_lines=max_repeated_lines,
                    depth=depth + 1,
                    json_aware=True,
                )
        text = strip_hogs(value, enabled=strip, max_line_chars=max_line_chars, max_repeated_lines=max_repeated_lines)
        text = process_source_truncation_markers(text)
        return [text] if text else []

    if isinstance(value, (int, float, bool)):
        return [str(value)]

    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            parts.extend(
                extract_text_parts(
                    item,
                    strip=strip,
                    max_line_chars=max_line_chars,
                    max_repeated_lines=max_repeated_lines,
                    depth=depth + 1,
                    json_aware=json_aware,
                )
            )
        return [p for p in parts if p]

    if isinstance(value, dict):
        value_type = str(value.get("type") or "").lower()
        if value_type in IMAGEISH_TYPES or any(k in value for k in ("image_url", "b64_json", "base64_image")):
            return [image_placeholder(value)]

        ordered_keys = (
            "text",
            "output_text",
            "input_text",
            "markdown",
            "message",
            "content",
            "summary",
            "transcript",
            "stdout",
            "stderr",
            "output",
            "result",
            "diff",
            "patch",
        )
        parts: list[str] = []
        for key in ordered_keys:
            if key in value:
                parts.extend(
                    extract_text_parts(
                        value.get(key),
                        strip=strip,
                        max_line_chars=max_line_chars,
                        max_repeated_lines=max_repeated_lines,
                        depth=depth + 1,
                        json_aware=json_aware,
                    )
                )

        if not parts:
            for key in ("item", "payload", "data", "event", "response"):
                if key in value:
                    parts.extend(
                        extract_text_parts(
                            value.get(key),
                            strip=strip,
                            max_line_chars=max_line_chars,
                            max_repeated_lines=max_repeated_lines,
                            depth=depth + 1,
                            json_aware=json_aware,
                        )
                    )
                    if parts:
                        break
        return [p for p in parts if p]

    text = strip_hogs(str(value), enabled=strip, max_line_chars=max_line_chars, max_repeated_lines=max_repeated_lines)
    text = process_source_truncation_markers(text)
    return [text] if text else []


def extract_text(value: Any, *, strip: bool, max_line_chars: int, max_repeated_lines: int, json_aware: bool = False) -> str:
    parts = extract_text_parts(value, strip=strip, max_line_chars=max_line_chars, max_repeated_lines=max_repeated_lines, json_aware=json_aware)
    # Preserve order while de-duplicating exact repeated payloads.
    return "\n\n".join(dict.fromkeys(p.strip() for p in parts if p.strip())).strip()


def parse_command_envelope(value: Any) -> tuple[str, dict[str, Any]]:
    """Return (command, metadata) from Codex/container-style arguments.

    Important: local Codex JSONL often stores command arguments as a JSON string:
    {"cmd":"...","workdir":"...","yield_time_ms":1000,"max_output_tokens":4000}
    The GUI displays only cmd; exporting the raw JSON was the main v3 mismatch.
    """
    meta: dict[str, Any] = {}

    if isinstance(value, str):
        parsed = maybe_json(value)
        if parsed is not None:
            return parse_command_envelope(parsed)
        return value, meta

    if isinstance(value, list):
        return " ".join(as_string(x) for x in value), meta

    if isinstance(value, dict):
        meta = {k: v for k, v in value.items() if k not in {"cmd", "command", "script", "code", "shell_command"}}
        for key in ("cmd", "command", "script", "code", "shell_command"):
            if key in value:
                return as_string(value.get(key)), meta
        if "argv" in value:
            return as_string(value.get("argv")), meta
        if "args" in value:
            return parse_command_envelope(value.get("args"))
        if "arguments" in value:
            return parse_command_envelope(value.get("arguments"))
        return "", meta

    return as_string(value), meta


def strip_powershell_wrapper(command: str) -> str:
    command = command.strip()
    if not command:
        return ""

    # C:\Program Files\PowerShell\7\pwsh.exe -Command <script>
    wrapper = re.compile(
        r"""^(?P<exe>(?:"[^"]*pwsh(?:\.exe)?"|[A-Za-z]:\\[^\r\n]*?pwsh(?:\.exe)?|pwsh(?:\.exe)?))\s+-Command\s+(?P<script>[\s\S]+)$""",
        re.IGNORECASE,
    )
    m = wrapper.match(command)
    if m:
        script = m.group("script").strip()
        if (script.startswith('"') and script.endswith('"')) or (script.startswith("'") and script.endswith("'")):
            script = script[1:-1]
        return script.strip()

    return command


def normalize_command(command: str) -> str:
    command = command.replace("\r\n", "\n").replace("\r", "\n").strip()
    command = strip_powershell_wrapper(command)
    return command.strip()


def command_key(command: str) -> str:
    cmd = normalize_command(command)
    cmd = re.sub(r"\s+", " ", cmd).strip().lower()
    return cmd


def extract_command(obj: dict[str, Any]) -> str:
    # Prefer arguments/call fields that are closest to user-visible tool invocations.
    for key in ("arguments", "args"):
        if key in obj:
            cmd, _meta = parse_command_envelope(obj.get(key))
            if cmd:
                return normalize_command(cmd)

    for key in ("command", "cmd", "shell_command", "script", "code"):
        if key in obj:
            cmd, _meta = parse_command_envelope(obj.get(key))
            if cmd:
                return normalize_command(cmd)

    for key in ("call", "action", "input"):
        if key in obj:
            cmd, _meta = parse_command_envelope(obj.get(key))
            if cmd:
                return normalize_command(cmd)

    return ""


def strip_codex_tool_metadata(text: str) -> tuple[str, dict[str, Any]]:
    """Remove Codex/container transport headers while preserving substantive output.

    The Codex GUI direct-copy view shows command stdout/stderr and a concise
    Success/Failure state, not container transport details such as Chunk ID,
    Wall time, Process exited, Original token count, and Output:. Keep those
    details out of normal Markdown while extracting exit_code for status.
    """
    meta: dict[str, Any] = {}
    if not text:
        return "", meta

    lines = text.splitlines()
    if not lines:
        return text, meta

    # Common container-tool shape:
    # Chunk ID: ...
    # Wall time: ...
    # Process exited with code 0
    # Original token count: ...
    # Output:
    # <substantive output>
    saw_transport_header = False
    output_idx: int | None = None
    kept: list[str] = []

    for i, line in enumerate(lines[:8]):
        stripped = line.strip()
        if stripped.startswith("Chunk ID:") or stripped.startswith("Wall time:") or stripped.startswith("Original token count:"):
            saw_transport_header = True
            continue
        m = re.match(r"Process exited with code\s+(-?\d+)", stripped)
        if m:
            saw_transport_header = True
            try:
                meta["exit_code"] = int(m.group(1))
            except ValueError:
                meta["exit_code"] = m.group(1)
            continue
        if stripped == "Output:":
            saw_transport_header = True
            output_idx = i + 1
            break
        kept.append(line)

    if output_idx is not None:
        audit_increment("cleaned", "tool_transport_header_block", 1)
        return "\n".join(lines[output_idx:]).strip(), meta

    if saw_transport_header:
        audit_increment("cleaned", "tool_transport_header_block", 1)
        # Fall back to dropping only recognized transport lines from the top.
        rest: list[str] = []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith(("Chunk ID:", "Wall time:", "Original token count:")):
                continue
            m = re.match(r"Process exited with code\s+(-?\d+)", stripped)
            if m:
                try:
                    meta["exit_code"] = int(m.group(1))
                except ValueError:
                    meta["exit_code"] = m.group(1)
                continue
            if stripped == "Output:":
                continue
            rest.append(line)
        return "\n".join(rest).strip(), meta

    return text, meta


def tool_output_metadata(obj: dict[str, Any]) -> dict[str, Any]:
    """Normalize completion aliases without treating command ``code`` as an exit code."""
    nested = obj.get("metadata")
    meta = dict(nested) if isinstance(nested, dict) else {}
    for key in ("exit_code", "exitCode", "code"):
        if key in meta:
            meta["exit_code"] = meta[key]
            break
    # Presence matters: an explicit null overrides a stale nested completion.
    for key in ("exit_code", "exitCode"):
        if key in obj:
            meta["exit_code"] = obj[key]
            break
    if "status" in obj:
        meta["status"] = obj["status"]
    return meta


def extract_output_and_meta(
    obj: dict[str, Any],
    *,
    strip: bool,
    max_line_chars: int,
    max_repeated_lines: int,
) -> tuple[str, dict[str, Any]]:
    root_meta = tool_output_metadata(obj)
    meta: dict[str, Any] = {}

    def literal_text(value: Any) -> str:
        # Console streams can themselves be JSON or start with "Output:".
        # They are recorded body text, not a tool transport envelope.
        return extract_text(value, strip=strip, max_line_chars=max_line_chars,
                            max_repeated_lines=max_repeated_lines, json_aware=False)

    aggregate = next((obj[key] for key in ("aggregated_output", "aggregatedOutput")
                      if isinstance(obj.get(key), str) and obj[key].strip()), None)
    if aggregate is not None:
        parts = [literal_text(aggregate)]
        for name in ("stdout", "stderr"):
            stream = obj.get(name)
            # Aggregates can have different truncation budgets. Retain the full
            # recorded stream when it adds text; overlapping text is intentional.
            # Compare raw strings before applying configured output cleanup.
            if isinstance(stream, str) and stream.strip() and stream not in aggregate:
                body = literal_text(stream)
                if body:
                    parts.append(f"Recorded full {name}:\n{body}")
        return "\n\n".join(part for part in parts if part), root_meta

    # Empty/null/non-string aggregates fall back to established alternatives.
    # output/result/content are alternative representations, not extra streams.
    for key in ("output", "result", "stdout", "text", "content", "message", "diff", "patch"):
        if key == "stdout":
            streams = [(name, literal_text(obj.get(name))) for name in ("stdout", "stderr")]
            streams = [(name, body) for name, body in streams if body]
            if streams:
                text = ("\n\n".join(f"{name}:\n{body}" for name, body in streams)
                        if len(streams) > 1 else streams[0][1])
                meta.update(root_meta)
                return text, meta
            continue
        if key not in obj:
            continue

        value = obj.get(key)
        parsed = maybe_json(value) if isinstance(value, str) else None
        if isinstance(parsed, dict):
            meta.update(tool_output_metadata(parsed))
            text = extract_text(
                parsed.get("output") if "output" in parsed else parsed,
                strip=strip,
                max_line_chars=max_line_chars,
                max_repeated_lines=max_repeated_lines,
                json_aware=True,
            )
        else:
            text = extract_text(
                value,
                strip=strip,
                max_line_chars=max_line_chars,
                max_repeated_lines=max_repeated_lines,
                json_aware=True,
            )

        if text:
            clean_text, transport_meta = strip_codex_tool_metadata(text)
            merged = dict(transport_meta)
            merged.update(meta)
            merged.update(root_meta)
            return clean_text, merged

    meta.update(root_meta)
    return "", meta


def summarize_tool_output(text: str, mode: str, max_chars: int) -> str:
    clean = text.strip()
    if not clean:
        return ""
    if mode == "none":
        audit_increment("summarized", "tool_output_omitted", 1)
        return ""
    if mode == "full":
        return clean
    if mode == "summary":
        audit_increment("summarized", "tool_output_summary", 1)
        first = clean.splitlines()[0][:300]
        return f"[tool output omitted: {len(clean):,} characters; first line: {first!r}]"
    if mode == "tail":
        if len(clean) <= max_chars:
            return clean
        audit_increment("summarized", "tool_output_tail_truncated", 1)
        return f"[EXPORTER TOOL OUTPUT TRUNCATED: kept final {max_chars:,} of {len(clean):,} characters]\n\n{clean[-max_chars:]}"
    raise ValueError(f"Unknown tool output mode: {mode}")


def guess_lang(text: str, fallback: str = "text") -> str:
    sample = text.lstrip()
    if not sample:
        return fallback
    if sample.startswith("{") or sample.startswith("["):
        return "json"
    if sample.startswith("diff --git") or sample.startswith("@@ "):
        return "diff"
    if sample.startswith("import ") or "export function " in sample or "const " in sample:
        return "ts"
    if "$ErrorActionPreference" in sample or "Get-Content " in sample or "npm run " in sample or sample.startswith("$ "):
        return "ps1"
    return fallback


def max_backtick_run(text: str) -> int:
    runs = [len(m.group(0)) for m in re.finditer(r"`+", text)]
    return max(runs) if runs else 0


def fenced_block(text: str, lang: str = "", ticks: int = 3) -> str:
    body = text.rstrip()
    fence_len = max(ticks, max_backtick_run(body) + 1)
    fence = "`" * fence_len
    return f"{fence}{lang}\n{body}\n{fence}"


def first_line(text: str, limit: int = 220) -> str:
    line = re.sub(r"\s+", " ", text.strip().splitlines()[0] if text.strip() else "")
    return line if len(line) <= limit else line[: limit - 1] + "…"


def first_command_line(command: str, limit: int = 220) -> str:
    lines = [ln.strip() for ln in command.strip().splitlines() if ln.strip()]
    if len(lines) > 1 and re.fullmatch(r"\$?ErrorActionPreference\s*=\s*['\"]Stop['\"]", lines[0], flags=re.IGNORECASE):
        line = lines[1]
    else:
        line = lines[0] if lines else ""
    line = re.sub(r"\s+", " ", line)
    return line if len(line) <= limit else line[: limit - 1] + "…"


def parse_apply_patch(command: str) -> list[dict[str, Any]]:
    """Parse an apply_patch payload into per-file edited/created/deleted blocks."""
    if "*** Begin Patch" not in command or "*** End Patch" not in command:
        return []

    files: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    current_path: str | None = None

    def flush() -> None:
        nonlocal current
        if current is not None:
            files.append(current)
            current = None

    for raw in command.splitlines():
        line = raw.rstrip("\n")
        if line.strip() in {"*** Begin Patch", "*** End Patch"}:
            continue

        m = re.match(r"\*\*\* (Add|Update|Delete) File:\s+(.+?)\s*$", line)
        if m:
            flush()
            op = m.group(1).lower()
            current_path = m.group(2).strip()
            current = {"op": op, "path": current_path, "lines": [], "added": 0, "removed": 0}
            continue

        if current is None:
            continue

        current["lines"].append(line)
        if line.startswith("+") and not line.startswith("+++"):
            current["added"] += 1
        elif line.startswith("-") and not line.startswith("---"):
            current["removed"] += 1

    flush()
    return files


def patch_lang_for_path(path: str, fallback: str = "diff") -> str:
    suffix = Path(path).suffix.lower()
    return {
        ".ts": "ts",
        ".tsx": "tsx",
        ".js": "js",
        ".jsx": "jsx",
        ".mjs": "js",
        ".cjs": "js",
        ".json": "json",
        ".md": "md",
        ".css": "css",
        ".html": "html",
        ".yml": "yaml",
        ".yaml": "yaml",
        ".ps1": "ps1",
        ".py": "python",
        ".sh": "bash",
    }.get(suffix, fallback)


def render_patch_file_block(file_info: dict[str, Any]) -> str:
    op = str(file_info.get("op") or "update")
    path = str(file_info.get("path") or "unknown")
    added = int(file_info.get("added") or 0)
    removed = int(file_info.get("removed") or 0)
    lines = [str(x) for x in file_info.get("lines") or []]

    if op == "add":
        label = "Created file"
        # Reconstruct added file contents without patch '+' markers when possible.
        content_lines = [ln[1:] for ln in lines if ln.startswith("+") and not ln.startswith("+++")]
        body = "\n".join(content_lines).rstrip()
        lang = patch_lang_for_path(path, "text")
    elif op == "delete":
        label = "Deleted file"
        content_lines = [ln[1:] for ln in lines if ln.startswith("-") and not ln.startswith("---")]
        body = "\n".join(content_lines).rstrip()
        lang = patch_lang_for_path(path, "text")
    else:
        label = "Edited file"
        body = "\n".join(lines).rstrip()
        lang = "diff"

    parts = [label, path, f"+{added}", f"-{removed}"]
    if body:
        parts.append(fenced_block(body, lang, 3))
    return "\n".join(parts)


def tool_completion_lines(meta: dict[str, Any], *, output_says_success: bool = False) -> list[str]:
    """Show recorded completion without claiming success for failed/running states."""
    exit_code = next((meta[key] for key in ("exit_code", "exitCode", "code") if key in meta), None)
    raw_status = meta.get("status")
    status = raw_status.strip() if isinstance(raw_status, str) else ""
    permits_success = not status or status.casefold() in {"completed", "success", "succeeded"}
    lines: list[str] = []
    if exit_code not in (None, ""):
        if (exit_code == 0 or str(exit_code) == "0") and permits_success:
            lines.append("Success (exit code 0)")
        else:
            lines.append(f"Exit code {exit_code}")
    elif output_says_success and permits_success:
        lines.append("Success")
    if status:
        lines.append(f"Status: {status}")
    return lines


def render_apply_patch_record(command: str, output: str, meta: dict[str, Any]) -> str:
    files = parse_apply_patch(command)
    if not files:
        return ""

    created = sum(1 for f in files if f.get("op") == "add")
    edited = sum(1 for f in files if f.get("op") == "update")
    deleted = sum(1 for f in files if f.get("op") == "delete")

    summary_bits: list[str] = []
    if created:
        summary_bits.append(f"Created {created} file" + ("" if created == 1 else "s"))
    if edited:
        summary_bits.append(f"Edited {edited} file" + ("" if edited == 1 else "s"))
    if deleted:
        summary_bits.append(f"Deleted {deleted} file" + ("" if deleted == 1 else "s"))

    parts: list[str] = [", ".join(summary_bits) if summary_bits else "Applied patch"]
    parts.extend(render_patch_file_block(f) for f in files)

    # Preserve meaningful apply_patch tool output, but avoid duplicating the raw
    # patch or noisy success JSON. The GUI usually shows the edited-file cards
    # plus Success.
    cleaned_output = (output or "").strip()
    if cleaned_output and not cleaned_output.lower().startswith("success. updated the following files"):
        parts.append(fenced_block(cleaned_output, guess_lang(cleaned_output, "text"), 3))

    parts.extend(tool_completion_lines(meta, output_says_success=cleaned_output.lower().startswith("success")))

    return "\n\n".join(p for p in parts if p).strip()


def render_action_record(
    *,
    title: str,
    command: str,
    output: str,
    meta: dict[str, Any],
    source_type: str,
    timestamp: str,
    seq: int,
) -> Record | None:
    title_l = (title or "").lower()
    cmd_key = command_key(command) if command else ""

    if command and ("*** Begin Patch" in command and "*** End Patch" in command):
        patch_text = render_apply_patch_record(command, output, meta)
        if patch_text:
            out_key = hashlib.sha256(patch_text.encode("utf-8", errors="ignore")).hexdigest()
            return Record("action", "tool", patch_text, timestamp, source_type or title, seq, cmd_key, out_key)

    completion = tool_completion_lines(meta)
    # Keep recorded completion even when an output-body policy hides the body.
    # Empty transport placeholders still do not create presentation records.
    if not command and not output and not completion:
        return None

    chunks: list[str] = []

    if command:
        chunks.append(f"Ran {first_command_line(command)}")
        chunks.append(fenced_block(f"$ {command}", "ps1", 3))

    if output:
        # GUI direct-copy output records usually do not show labels such as
        # ``Action mcp_tool_call_end`` or ``Action write_stdin``; the output
        # itself is the substantive content.
        chunks.append(fenced_block(output, guess_lang(output, "text"), 3))

    chunks.extend(completion)

    text = "\n\n".join(chunks).strip()
    if not text:
        return None

    out_key = hashlib.sha256(output.encode("utf-8", errors="ignore")).hexdigest() if output else ""
    return Record("action", "tool", text, timestamp, source_type, seq, cmd_key, out_key)


def extract_action_record(
    obj: dict[str, Any],
    *,
    timestamp: str,
    source_type: str,
    seq: int,
    strip: bool,
    max_line_chars: int,
    max_repeated_lines: int,
    tool_outputs: str,
    max_tool_chars: int,
) -> Record | None:
    title = as_string(obj.get("title") or obj.get("name") or obj.get("type") or source_type or "action")
    command = extract_command(obj)
    output, meta = extract_output_and_meta(obj, strip=strip, max_line_chars=max_line_chars, max_repeated_lines=max_repeated_lines)
    output = summarize_tool_output(output, tool_outputs, max_tool_chars)

    return render_action_record(title=title, command=command, output=output, meta=meta, source_type=source_type, timestamp=timestamp, seq=seq)


def get_timestamp(obj: dict[str, Any]) -> str:
    from codex_exporter.timestamps import extract_source_timestamp
    return extract_source_timestamp(obj)


def event_type_blob(obj: dict[str, Any]) -> tuple[str, dict[str, Any], str, dict[str, Any], str]:
    top_type = str(obj.get("type") or "")
    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
    payload_type = str(payload.get("type") or "")
    item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
    item_type = str(item.get("type") or "")
    return top_type, payload, payload_type, item, item_type


def event_key(obj: dict[str, Any]) -> str:
    top_type, _payload, payload_type, _item, item_type = event_type_blob(obj)
    return "/".join(part or "-" for part in (top_type, payload_type, item_type))


def extract_reasoning_summary(payload: dict[str, Any]) -> str:
    """Return only Codex's explicit summary surface, never encrypted/raw reasoning."""
    summary = payload.get("summary") or payload.get("summary_text")
    if not summary:
        return ""
    return extract_text(
        summary,
        strip=True,
        max_line_chars=20_000,
        max_repeated_lines=25,
        json_aware=True,
    ).strip()


# Exact discriminator registries for auditing action-disabled views. The
# renderer's ACTION_HINTS are compatibility heuristics, not proof that an
# arbitrary future tool-like schema is understood. Keep these names explicit.
# Native names: openai/codex codex-rs/protocol/src/items.rs (TurnItem).
# Response/event names: protocol/src/models.rs and protocol/src/protocol.rs;
# local_shell_call_output and event/item wrappers also have repository fixtures.
KNOWN_NATIVE_ACTION_ITEMS = frozenset({
    "commandexecution", "functioncalloutput", "dynamictoolcall", "filechange",
    "extension", "mcptoolcall", "imageview",
})
KNOWN_RESPONSE_ACTION_TYPES = frozenset({
    "function_call", "function_call_output", "custom_tool_call", "custom_tool_call_output",
    "local_shell_call", "local_shell_call_output", "mcp_tool_call_output",
    "web_search_call", "tool_search_call", "tool_search_output", "image_generation_call",
})
KNOWN_LEGACY_ACTION_EVENTS = frozenset({
    "exec_command_begin", "exec_command_end", "patch_apply_begin", "patch_apply_updated",
    "patch_apply_end", "mcp_tool_call_begin", "mcp_tool_call_end",
    "dynamic_tool_call_request", "dynamic_tool_call_response", "view_image_tool_call",
})


def is_known_action_schema(obj: dict[str, Any]) -> bool:
    """Recognize supported action envelopes using discriminator strings only.

    This must never extract, parse, stringify, or traverse command/output bodies:
    a message-only selection may skip gigabytes of those fields. Known action
    identity does not assert that every possible body field has a rendered view.
    """
    top, payload, payload_type, item, item_type = event_type_blob(obj)
    subtype = item_type.casefold()
    if top == "event_msg" and payload_type in {"item_started", "item_updated", "item_completed"}:
        return subtype in KNOWN_NATIVE_ACTION_ITEMS or subtype in KNOWN_RESPONSE_ACTION_TYPES
    if top in {"event", "response_item", "event_msg"}:
        if item:
            return payload_type == "item" and subtype in KNOWN_RESPONSE_ACTION_TYPES
        return (payload_type in KNOWN_RESPONSE_ACTION_TYPES or
                (top in {"event", "event_msg"} and payload_type in KNOWN_LEGACY_ACTION_EVENTS))
    return not payload and top in KNOWN_RESPONSE_ACTION_TYPES | KNOWN_LEGACY_ACTION_EVENTS


def known_ignored_reason(obj: dict[str, Any], include_reasoning_summaries: bool, *, include_actions: bool = True) -> str:
    if isinstance(obj.get('cloud_record'), dict) and obj['cloud_record'].get('kind') in ('item', 'turn'):
        from codex_exporter.cloud_records import cloud_ignored_reason
        return cloud_ignored_reason(obj, include_actions=include_actions,
                                    include_reasoning_summaries=include_reasoning_summaries)
    top_type, _payload, payload_type, _item, item_type = event_type_blob(obj)
    ptype = (payload_type if payload_type not in {"item_completed", "item_started", "item_updated"} else item_type).casefold()
    if not include_actions and is_known_action_schema(obj):
        return "action_rendering_disabled"
    if top_type == "response_item" and ptype == "configuration_update":
        return "configuration_metadata"
    if top_type == "response_item" and ptype == "additional_tools":
        return "tool_catalog_metadata"
    if top_type == "token_usage_record" or ptype == "token_count":
        return "telemetry_token_count"
    if ptype == "agent_reasoning":
        return "raw_reasoning_not_exported"
    if ptype == "reasoning":
        return "reasoning_summary_empty" if include_reasoning_summaries else "reasoning_summary_opt_in_disabled"
    if top_type == "event_msg" and payload_type == "item_completed" and ptype == "contextcompaction":
        return "context_history_event"
    if top_type in {"turn_context", "session_meta", "world_state"}:
        return "metadata_only"
    if top_type == "compacted" or ptype in {"context_compacted", "thread_rolled_back"}:
        return "context_history_event"
    if ptype in {"task_started", "task_complete", "turn_aborted", "thread_goal_updated", "thread_settings_applied"}:
        return "lifecycle_event"
    if ptype in {"web_search_call", "web_search_end", "tool_search_call", "tool_search_output", "mcp_tool_call_end", "view_image_tool_call"}:
        return "unsupported_tool_lifecycle_or_specialized_event"
    if top_type == "response_item" and ptype in {"message", "function_call", "function_call_output", "custom_tool_call", "custom_tool_call_output"}:
        return "known_response_item_not_rendered_or_duplicate"
    if top_type == "event_msg" and ptype == "error":
        return "runtime_error_event"
    return "unrecognized_schema"


def records_from_replacement_history(
    history: list[Any],
    *,
    timestamp: str,
    include_actions: bool,
    include_reasoning_summaries: bool,
    tool_outputs: str,
    max_tool_chars: int,
    strip: bool,
    max_line_chars: int,
    max_repeated_lines: int,
) -> list[Record]:
    reconstructed: list[Record] = []
    for offset, item in enumerate(history):
        if not isinstance(item, dict):
            continue
        pseudo = {"timestamp": timestamp, "type": "response_item", "payload": {"type": "item", "item": item}}
        rec = classify_record(
            pseudo,
            seq=-(offset + 1),
            include_actions=include_actions,
            include_reasoning_summaries=include_reasoning_summaries,
            tool_outputs=tool_outputs,
            max_tool_chars=max_tool_chars,
            strip=strip,
            max_line_chars=max_line_chars,
            max_repeated_lines=max_repeated_lines,
        )
        if rec and rec.text.strip():
            reconstructed.append(rec)
    return post_process_records(reconstructed)


def apply_rollback_to_records(records: list[Record], num_turns: int) -> list[Record]:
    if num_turns <= 0:
        return records
    user_positions = [i for i, rec in enumerate(records) if rec.kind == "message" and rec.role == "user"]
    if not user_positions:
        return []
    cut = user_positions[-num_turns] if num_turns <= len(user_positions) else 0
    return records[:cut]


def _classify_record(
    obj: dict[str, Any],
    *,
    seq: int,
    include_actions: bool,
    include_reasoning_summaries: bool = False,
    tool_outputs: str,
    max_tool_chars: int,
    strip: bool,
    max_line_chars: int,
    max_repeated_lines: int,
) -> Record | None:
    timestamp = get_timestamp(obj)
    if isinstance(obj.get('cloud_record'), dict) and obj['cloud_record'].get('kind') in ('item', 'turn'):
        from codex_exporter.cloud_records import classify_cloud_item
        return classify_cloud_item(obj, cli_module=sys.modules.get(__name__), seq=seq, timestamp=timestamp,
            include_actions=include_actions, include_reasoning_summaries=include_reasoning_summaries,
            tool_outputs=tool_outputs, max_tool_chars=max_tool_chars, strip=strip,
            max_line_chars=max_line_chars, max_repeated_lines=max_repeated_lines)
    top_type, payload, payload_type, item, item_type = event_type_blob(obj)
    type_blob = " ".join([top_type, payload_type, item_type]).lower()

    reasoning_payload = item if item_type.casefold() == "reasoning" else payload
    if include_reasoning_summaries and (item_type.casefold() == "reasoning" or payload_type.casefold() == "reasoning"):
        summary = extract_reasoning_summary(reasoning_payload)
        if summary:
            return Record(
                "note",
                "assistant",
                "Reasoning summary (explicit Codex summary; opt-in)\n\n" + summary,
                timestamp,
                "reasoning_summary",
                seq,
            )

    # Newer desktop/app-server item-completed snapshots have capitalized type
    # names and do not necessarily carry a role. Earlier releases wrongly put
    # substantive user/agent/file-change records into the unknown-event sidecar.
    if top_type == "event_msg" and payload_type == "item_completed" and item:
        subtype = item_type.casefold()
        if subtype in {"usermessage", "agentmessage"}:
            text = extract_text(item.get("content") or item.get("text") or item.get("message"),
                strip=strip, max_line_chars=max_line_chars, max_repeated_lines=max_repeated_lines)
            if text:
                return Record("message", "user" if subtype == "usermessage" else "assistant",
                              text, timestamp, item_type, seq)
        if subtype == "filechange" and include_actions:
            changes = item.get("changes")
            sections = [f"File change status: {item.get('status', 'unknown')}"]
            if isinstance(changes, dict):
                for pathname, change in changes.items():
                    sections.append(f"File: {pathname}")
                    if isinstance(change, dict):
                        sections.append(f"Change type: {change.get('type', 'unknown')}")
                        # The complete recorded content remains intact; no excerpt cap.
                        for field, value in change.items():
                            if field == "type":
                                continue
                            sections.append(f"{field}:\n" + (value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)))
                    else:
                        sections.append(change if isinstance(change, str) else json.dumps(change, ensure_ascii=False))
            for field in ("stdout", "stderr"):
                if item.get(field):
                    sections.append(f"{field}:\n" + str(item[field]))
            return Record("action", "tool", "\n\n".join(sections), timestamp, item_type, seq)
        if subtype == "extension" and include_actions:
            # Query/action/result data are meaningful even when no conventional
            # action text keys are present. Preserve all values with their keys.
            body = json.dumps(item, ensure_ascii=False, indent=2)
            return Record("action", "tool", "Extension activity\n\n" + body, timestamp, item_type, seq)
        if subtype == "imageview" and include_actions and item.get("path"):
            return Record("note", "tool", "Image viewed (external file reference, image bytes not embedded): " + str(item["path"]),
                          timestamp, item_type, seq)
        if subtype == "mcptoolcall" and include_actions:
            # Fallback for MCP items lacking the usual command/output text.
            return Record("action", "tool", "MCP tool item\n\n" + json.dumps(item, ensure_ascii=False, indent=2),
                          timestamp, item_type, seq)

    if any(h in type_blob for h in NOISY_TYPE_HINTS):
        return None

    # Response item messages.
    if item:
        item_role = str(item.get("role") or "")
        if (item_type == "message" or item_type in MESSAGE_TYPES) and item_role in {"user", "assistant", "system"}:
            text = extract_text(
                item.get("content") or item.get("message") or item.get("text"),
                strip=strip,
                max_line_chars=max_line_chars,
                max_repeated_lines=max_repeated_lines,
            )
            if text:
                return Record("message", item_role, text, timestamp, item_type, seq)

        if include_actions and any(h in item_type.lower() for h in ACTION_HINTS):
            parsed_action = extract_action_record(
                item,
                timestamp=timestamp,
                source_type=item_type,
                seq=seq,
                strip=strip,
                max_line_chars=max_line_chars,
                max_repeated_lines=max_repeated_lines,
                tool_outputs=tool_outputs,
                max_tool_chars=max_tool_chars,
            )
            if parsed_action is not None:
                return parsed_action

    # Codex app/CLI message shapes.
    if payload_type in {"user_message", "agent_message", "assistant_message"}:
        role = "user" if payload_type == "user_message" else "assistant"
        text = extract_text(
            payload.get("message") or payload.get("text") or payload.get("content"),
            strip=strip,
            max_line_chars=max_line_chars,
            max_repeated_lines=max_repeated_lines,
        )
        if text:
            return Record("message", role, text, timestamp, payload_type, seq)

    # Generic assistant messages sometimes live directly on payload.
    role = str(payload.get("role") or obj.get("role") or "")
    if role in {"user", "assistant", "system"} and any(k in payload for k in ("text", "content", "message")):
        text = extract_text(
            payload.get("message") or payload.get("text") or payload.get("content"),
            strip=strip,
            max_line_chars=max_line_chars,
            max_repeated_lines=max_repeated_lines,
        )
        if text:
            return Record("message", role, text, timestamp, payload_type or top_type, seq)

    if include_actions and any(h in type_blob for h in ACTION_HINTS):
        action_obj = payload if payload else obj
        rec = extract_action_record(
            action_obj,
            timestamp=timestamp,
            source_type=payload_type or top_type,
            seq=seq,
            strip=strip,
            max_line_chars=max_line_chars,
            max_repeated_lines=max_repeated_lines,
            tool_outputs=tool_outputs,
            max_tool_chars=max_tool_chars,
        )
        if rec:
            return rec

    if (top_type == "event_msg" and payload_type == "item_completed" and
            item_type.casefold() == "mcptoolcall" and include_actions):
        return Record("action", "tool", "MCP tool completion\n\n" +
                      json.dumps(item, ensure_ascii=False, indent=2), timestamp, item_type, seq)

    # Native media-only prompts still define a user turn. Keep a stable marker;
    # the exact image/audio payload remains in the matching native JSONL.
    from codex_exporter.selection import native_user_text
    native_prompt = native_user_text(obj)
    if native_prompt:
        return Record('message', 'user', native_prompt, timestamp, payload_type or top_type, seq)
    return None


def classify_record(
    obj: dict[str, Any], *, seq: int, include_actions: bool,
    include_reasoning_summaries: bool = False, tool_outputs: str, max_tool_chars: int,
    strip: bool, max_line_chars: int, max_repeated_lines: int,
) -> Record | None:
    record = _classify_record(obj, seq=seq, include_actions=include_actions,
        include_reasoning_summaries=include_reasoning_summaries, tool_outputs=tool_outputs,
        max_tool_chars=max_tool_chars, strip=strip, max_line_chars=max_line_chars,
        max_repeated_lines=max_repeated_lines)
    if record is not None:
        top, payload, ptype, item, itype = event_type_blob(obj)
        origins = (item, payload, obj)
        record.item_ids = tuple(dict.fromkeys(str(value) for origin in origins
            for key in ('id', 'item_id', 'message_id', 'event_id', 'client_id')
            if (value := origin.get(key))))
        record.call_id = next((str(origin[key]) for origin in origins
            for key in ('call_id', 'callId') if origin.get(key)), '')
        record.turn_id = next((str(origin['turn_id']) for origin in origins if origin.get('turn_id')), '')
        record.source_kind = '/'.join((top, ptype, itype))
    return record


def is_command_only_action(rec: Record) -> bool:
    return rec.kind == "action" and bool(rec.command_key) and not rec.output_key


def is_output_only_action(rec: Record) -> bool:
    return rec.kind == "action" and bool(rec.output_key) and not rec.command_key


def merge_command_outputs(records: list[Record]) -> list[Record]:
    """Join matching tool occurrences while retaining command source order.

    Parallel completions may arrive out of order. Explicit call IDs take
    precedence; an ID-less pair is joined only when exactly one ID-less command
    is pending. Ambiguous or mismatched calls remain separate complete records.
    """
    merged: list[Record] = []
    pending: list[int] = []
    for rec in records:
        if rec.kind != "action":
            pending.clear()
        elif is_command_only_action(rec):
            pending.append(len(merged))
        elif is_output_only_action(rec):
            if rec.call_id:
                matches = [position for position in pending if merged[position].call_id == rec.call_id]
            else:
                matches = [position for position in pending if not merged[position].call_id] if len(pending) == 1 else []
            if len(matches) == 1:
                position = matches[0]
                cmd = merged[position]
                if not (cmd.turn_id and rec.turn_id and cmd.turn_id != rec.turn_id):
                    cmd.text = "\n\n".join(part for part in (cmd.text.rstrip(), rec.text.rstrip()) if part).strip()
                    cmd.output_key = rec.output_key
                    cmd.timestamp = cmd.timestamp or rec.timestamp
                    merge_record_provenance(cmd, rec)
                    pending.remove(position)
                    continue
        else:
            pending.clear()
        merged.append(rec)
    return merged


def action_summary_for_block(block: list[Record]) -> str:
    command_count = sum(1 for r in block if r.kind == "action" and (r.command_key or r.text.startswith("Ran ")))
    created = sum(len(re.findall(r"(?m)^Created file$", r.text)) for r in block)
    edited = sum(len(re.findall(r"(?m)^Edited file$", r.text)) for r in block)
    deleted = sum(len(re.findall(r"(?m)^Deleted file$", r.text)) for r in block)

    bits: list[str] = []
    if created:
        bits.append(f"Created {created} file" + ("" if created == 1 else "s"))
    if edited:
        bits.append(f"Edited {edited} file" + ("" if edited == 1 else "s"))
    if deleted:
        bits.append(f"Deleted {deleted} file" + ("" if deleted == 1 else "s"))
    if command_count:
        bits.append(f"ran {command_count} command" + ("" if command_count == 1 else "s"))

    if not bits:
        return ""
    if len(bits) == 1 and bits[0].startswith("ran "):
        return bits[0][:1].upper() + bits[0][1:]
    return ", ".join(bits)


def insert_action_group_summaries(records: list[Record]) -> list[Record]:
    """Add Codex-GUI-style rollup lines before contiguous action blocks."""
    out: list[Record] = []
    i = 0
    while i < len(records):
        rec = records[i]
        if rec.kind != "action":
            out.append(rec)
            i += 1
            continue

        j = i
        block: list[Record] = []
        while j < len(records) and records[j].kind == "action":
            block.append(records[j])
            j += 1

        summary = action_summary_for_block(block)
        if summary:
            out.append(Record("note", "system", summary, block[0].timestamp, "summary", block[0].seq,
                              source_seqs=tuple(sorted({n for r in block for n in r.source_seqs}))))
        out.extend(block)
        i = j

    return out


def post_process_records(records: list[Record]) -> list[Record]:
    """Remove exporter-induced duplicates, merge split command/output records,
    and add GUI-like action summaries while preserving chronological order."""
    processed: list[Record] = []
    recent_actions: list[Record] = []

    for rec in records:
        if rec.kind == 'message' and rec.role == 'user':
            recent_actions.clear()
        if rec.kind == 'action':
            mirror = next((previous for previous in reversed(recent_actions)
                           if same_record_occurrence(previous, rec, require_identity=True)), None)
            if mirror is not None:
                merge_record_provenance(mirror, rec)
                continue
            recent_actions.append(rec)
            recent_actions = recent_actions[-12:]

        # Remove empty/noisy apply_patch/action cards if any escaped extraction.
        if rec.kind == "action" and rec.text.strip() in {"Action `apply_patch`", "Action `patch_apply_end`", "Action `tool`"}:
            continue

        processed.append(rec)

    processed = merge_command_outputs(processed)
    processed = insert_action_group_summaries(processed)
    return processed


def walk_json_values(value: Any, *, depth: int = 0) -> list[Any]:
    """Small bounded JSON walker used only for metadata discovery."""
    if depth > 10:
        return []
    out = [value]
    if isinstance(value, dict):
        for v in value.values():
            out.extend(walk_json_values(v, depth=depth + 1))
    elif isinstance(value, list):
        for v in value:
            out.extend(walk_json_values(v, depth=depth + 1))
    return out


class _UniqueMetadataValues(list):
    """Transient ordered values with constant-time membership during parsing.

    JSON encoders see an ordinary list; the set is an attribute, never a metadata
    key. Only add_unique_meta writes these buckets. parse_session materializes
    plain lists before returning, releasing the cache before rendering begins.
    """

    __slots__ = ('_seen',)

    def __init__(self, values=()):
        super().__init__(values)
        self._seen = set(self)

    def add_unique(self, value: str) -> None:
        if value not in self._seen:
            self._seen.add(value)
            super().append(value)


def add_unique_meta(meta: dict[str, Any], key: str, value: str) -> None:
    value = str(value).strip()
    if not value:
        return
    bucket = meta.get(key)
    if not isinstance(bucket, _UniqueMetadataValues):
        bucket = _UniqueMetadataValues(bucket if bucket is not None else ())
        meta[key] = bucket
    bucket.add_unique(value)


def update_session_metadata_from_event(meta: dict[str, Any], obj: dict[str, Any]) -> None:
    """Extract only structural session/turn metadata, never arbitrary tool payloads."""
    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
    candidates: list[dict[str, Any]] = [obj, payload]
    for key in ("session", "metadata", "settings", "model_info", "collaboration_mode", "reasoning"):
        value = payload.get(key)
        if isinstance(value, dict):
            candidates.append(value)
    for candidate in candidates:
        for k, v in candidate.items():
            key = str(k).lower()
            if v is None:
                continue
            if key in {"model", "model_id", "model_slug", "selected_model", "active_model"} and isinstance(v, str):
                cleaned = v.strip()
                if cleaned and len(cleaned) <= 100 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+-]*", cleaned):
                    add_unique_meta(meta, "_models_seen", cleaned)
            elif key in {"effort", "reasoning_effort"} and isinstance(v, str):
                add_unique_meta(meta, "_reasoning_efforts_seen", v)
            elif key in {"title", "thread_title"} and isinstance(v, str) and v.strip():
                add_unique_meta(meta, "_candidate_titles", v)
            elif key in {"created_at", "createdat", "create_time", "created"} and isinstance(v, str):
                add_unique_meta(meta, "_created_candidates", v)
            elif key in {"updated_at", "updatedat", "modified_at", "last_updated", "timestamp", "time"} and isinstance(v, str):
                add_unique_meta(meta, "_updated_candidates", v)
            elif key in {"cwd", "working_directory", "workspace"} and isinstance(v, str) and v.strip():
                meta.setdefault("cwd", v.strip())


def _large_text_metrics(text: str) -> tuple[int, int] | None:
    if len(text) < 1_000_000:
        return None
    cached = _LARGE_TEXT_METRIC_CACHE.get(id(text))
    if cached is not None and cached[0] is text:
        return cached[1], cached[2]
    tokens = len(_TOKEN_ENCODER.encode(text, disallowed_special=())) if _TOKEN_ENCODER is not None else len(re.findall(r"\w+|[^\w\s]", text, flags=re.UNICODE))
    lines = text.count("\n") + (0 if text.endswith(("\n", "\r")) else 1)
    if len(_LARGE_TEXT_METRIC_CACHE) >= 4:
        _LARGE_TEXT_METRIC_CACHE.clear()
    _LARGE_TEXT_METRIC_CACHE[id(text)] = (text, tokens, lines)
    return tokens, lines


def approx_token_count(text: str) -> int:
    """Count tokens with the configured counter.

    With tiktoken this is exact for the explicitly named encoding, not a claim
    about a model's complete chat/tool framing. The dependency-free fallback is
    deliberately and explicitly labelled a regex estimate.
    """
    if not text:
        return 0
    metrics = _large_text_metrics(text)
    if metrics is not None:
        return metrics[0]
    if _TOKEN_ENCODER is not None:
        return len(_TOKEN_ENCODER.encode(text, disallowed_special=()))
    return len(re.findall(r"\w+|[^\w\s]", text, flags=re.UNICODE))


def count_lines(text: str) -> int:
    if not text:
        return 0
    metrics = _large_text_metrics(text)
    if metrics is not None:
        return metrics[1]
    return text.count("\n") + (0 if text.endswith(("\n", "\r")) else 1)


def yaml_quote(value: Any) -> str:
    s = "" if value is None else str(value)
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def yaml_list(values: list[str], indent: str = "  ") -> list[str]:
    if not values:
        return [indent + "- " + yaml_quote("unknown")]
    return [indent + "- " + yaml_quote(v) for v in values]


def timestamp_range(records: list[Record]) -> tuple[str, str]:
    stamps = [r.timestamp for r in records if r.timestamp]
    return (stamps[0], stamps[-1]) if stamps else ("", "")


def record_line_count(records: list[Record]) -> int:
    return sum(count_lines(r.text) for r in records if r.text)


def record_token_count(records: list[Record]) -> int:
    return sum(approx_token_count(r.text) for r in records if r.text)


def split_prompt_response_blocks(records: list[Record], *, turn_index=None) -> list[dict[str, Any]]:
    """Return prompt/response blocks, optionally using authoritative native anchors.

    A completed UserMessage mirror may arrive after its response. Chronological
    selector listings use the native index so that mirror cannot renumber turns.
    Render-only/live-context callers retain their existing presentation grouping.
    """
    if turn_index is None:
        user_positions = [i for i, r in enumerate(records) if r.kind == "message" and r.role == "user"]
    else:
        anchors = {turn.line for turn in turn_index.turns}
        positions = {}
        for position, record in enumerate(records):
            if record.kind == "message" and record.role == "user":
                for line in record.source_seqs:
                    if line in anchors:
                        positions.setdefault(line, position)
        missing = anchors.difference(positions)
        if missing:
            raise RuntimeError(f'{len(missing):,} indexed user prompts have no rendered source provenance; cannot number responses exactly.')
        user_positions = [positions[turn.line] for turn in turn_index.turns]
    blocks: list[dict[str, Any]] = []
    for idx, start in enumerate(user_positions, 1):
        end = user_positions[idx] if idx < len(user_positions) else len(records)
        prompt = records[start]
        response_records = [r for r in records[start + 1 : end] if r.role != "user"]
        blocks.append({"index": idx, "prompt": prompt, "response": response_records, "start": start, "end": end})
    return blocks


def count_file_cards(records: list[Record], label: str) -> int:
    pattern = re.compile(rf"(?m)^{re.escape(label)}$")
    return sum(len(pattern.findall(r.text)) for r in records if r.text)


def collect_models(records: list[Record], meta: dict[str, Any]) -> list[str]:
    del records
    models: list[str] = []
    for value in meta.get("_models_seen", []) or []:
        if isinstance(value, str):
            cleaned = value.strip()
            if cleaned and cleaned not in models:
                models.append(cleaned)
    return models


def selected_source_truncation_summary(records: list[Record]) -> tuple[int, int]:
    """Count source-loss sentinels that survive into the selected record set."""
    count = 0
    tokens = 0
    annotated = re.compile(
        r"\[SOURCE TOOL OUTPUT TRUNCATED BY CODEX BEFORE EXPORT:\s*"
        r"(?P<count>[0-9][0-9,]*)\s+tokens omitted;[^\]]*\]",
        re.IGNORECASE,
    )
    for record in records:
        text = record.text or ""
        annotated_matches = list(annotated.finditer(text))
        count += len(annotated_matches)
        tokens += sum(int(match.group("count").replace(",", "")) for match in annotated_matches)
        # Under --source-truncation preserve, the original ellipsis marker remains.
        preserved_matches = list(SOURCE_TRUNCATION_RE.finditer(annotated.sub("", text)))
        count += len(preserved_matches)
        tokens += sum(int(match.group("count").replace(",", "")) for match in preserved_matches)
    return count, tokens


def export_summary(records: list[Record], meta: dict[str, Any]) -> dict[str, Any]:
    blocks = split_prompt_response_blocks(records)
    created, updated = timestamp_range(records)
    assistant_messages = [r for r in records if r.kind == "message" and r.role == "assistant"]
    user_messages = [r for r in records if r.kind == "message" and r.role == "user"]
    action_records = [r for r in records if r.kind == "action"]
    note_records = [r for r in records if r.kind == "note"]
    selected_truncation_count, selected_truncation_tokens = selected_source_truncation_summary(records)
    return {
        "created_at": created,
        "updated_at": updated,
        "prompt_count": len(user_messages),
        "response_count": len(blocks),
        "assistant_message_count": len(assistant_messages),
        "action_record_count": len(action_records),
        "note_record_count": len(note_records),
        "created_file_cards": count_file_cards(records, "Created file"),
        "edited_file_cards": count_file_cards(records, "Edited file"),
        "deleted_file_cards": count_file_cards(records, "Deleted file"),
        "models": collect_models(records, meta),
        "record_count": len(records),
        "source_event_count": meta.get("_source_event_count", 0),
        "parse_error_count": meta.get("_parse_error_count", 0),
        "repaired_json_line_count": meta.get("_repaired_json_line_count", 0),
        "reconstruction_mode": meta.get("_reconstruction_mode", "chronological_source_history"),
        "compactions_applied": meta.get("_compactions_applied", 0),
        "rollbacks_applied": meta.get("_rollbacks_applied", 0),
        "unknown_event_count": sum((meta.get("_unknown_event_types") or {}).values()),
        "ignored_event_count": sum((meta.get("_ignored_event_types") or {}).values()),
        "source_truncation_markers": int(meta.get("_raw_source_truncation_marker_count", 0)),
        "source_truncation_tokens_reported": int(meta.get("_raw_source_truncation_tokens_reported", 0)),
        "extracted_source_truncation_markers": int(_RUNTIME_AUDIT.get("source_truncation_markers", 0)),
        "extracted_source_truncation_tokens_reported": int(_RUNTIME_AUDIT.get("source_truncation_tokens_reported", 0)),
        "rendered_source_truncation_markers": selected_truncation_count,
        "rendered_source_truncation_tokens_reported": selected_truncation_tokens,
    }


def markdown_table_row(values: list[Any]) -> str:
    def cell(v: Any) -> str:
        s = "" if v is None else str(v)
        s = s.replace("\n", " ").replace("|", "\\|")
        return s
    return "| " + " | ".join(cell(v) for v in values) + " |"


def turn_preview(text: str, limit: int = 120) -> str:
    s = re.sub(r"\s+", " ", text.strip())
    return (s[: limit - 1] + "…") if len(s) > limit else s


def source_file_sha256(source: Path) -> str:
    """Hash a file incrementally for compatibility callers without a snapshot."""
    digest = hashlib.sha256()
    with source.open('rb') as stream:
        for chunk in iter(lambda: stream.read(4 * 1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def render_thread_frontmatter(
    *,
    title: str,
    session_id: str | None,
    source: Path,
    source_sha: str,
    mode: str,
    summary: dict[str, Any],
    total_lines_placeholder: str = "__CODEX_EXPORT_TOTAL_LINES__",
    total_tokens_placeholder: str = "__CODEX_EXPORT_TOKEN_COUNT__",
    source_snapshot: dict[str, Any] | None = None,
) -> str:
    from codex_exporter.cloud_sources import hash_scope
    token = token_counter_info()
    lines: list[str] = [
        "---",
        f"title: {yaml_quote(title)}",
        f"session_id: {yaml_quote(session_id or '')}",
        f"source_jsonl: {yaml_quote(str(source))}",
        f"source_sha256: {yaml_quote(source_sha)}",
        f"exported_at: {yaml_quote(datetime.now().isoformat(timespec='seconds'))}",
        f"thread_created_at: {yaml_quote(summary.get('created_at', ''))}",
        f"thread_updated_at: {yaml_quote(summary.get('updated_at', ''))}",
        f"mode: {yaml_quote(mode)}",
        f"history_semantics: {yaml_quote(summary.get('reconstruction_mode', 'chronological_source_history'))}",
        "models_used:",
        *yaml_list(summary.get("models", [])),
        f"prompt_count: {summary.get('prompt_count', 0)}",
        f"response_count: {summary.get('response_count', 0)}",
        f"assistant_message_count: {summary.get('assistant_message_count', 0)}",
        f"action_record_count: {summary.get('action_record_count', 0)}",
        f"created_file_cards: {summary.get('created_file_cards', 0)}",
        f"edited_file_cards: {summary.get('edited_file_cards', 0)}",
        f"deleted_file_cards: {summary.get('deleted_file_cards', 0)}",
        f"source_event_count: {summary.get('source_event_count', 0)}",
        f"parse_error_count: {summary.get('parse_error_count', 0)}",
        f"repaired_json_line_count: {summary.get('repaired_json_line_count', 0)}",
        f"ignored_event_count: {summary.get('ignored_event_count', 0)}",
        f"unknown_event_count: {summary.get('unknown_event_count', 0)}",
        f"compactions_applied: {summary.get('compactions_applied', 0)}",
        f"rollbacks_applied: {summary.get('rollbacks_applied', 0)}",
        f"source_truncation_marker_count: {summary.get('source_truncation_markers', 0)}",
        f"source_truncation_tokens_reported: {summary.get('source_truncation_tokens_reported', 0)}",
        f"extracted_source_truncation_marker_count: {summary.get('extracted_source_truncation_markers', 0)}",
        f"extracted_source_truncation_tokens_reported: {summary.get('extracted_source_truncation_tokens_reported', 0)}",
        f"rendered_source_truncation_marker_count: {summary.get('rendered_source_truncation_markers', 0)}",
        f"rendered_source_truncation_tokens_reported: {summary.get('rendered_source_truncation_tokens_reported', 0)}",
        f"total_lines: {total_lines_placeholder}",
        f"token_count: {total_tokens_placeholder}",
        f"token_count_method: {yaml_quote(token.get('method', 'unknown'))}",
        f"token_encoding: {yaml_quote(token.get('encoding', 'none'))}",
        f"tokenizer_library: {yaml_quote(token.get('library', 'builtin'))}",
        f"tokenizer_version: {yaml_quote(token.get('version', ''))}",
        f"token_count_exact_for_encoding: {str(bool(token.get('exact_for_encoding'))).lower()}",
        f"token_special_text_policy: {yaml_quote(token.get('special_token_policy', 'ordinary_text'))}",
        "---",
        "",
    ]
    if source_snapshot:
        lines[-2:-2] = [
            f"source_snapshot_policy: {yaml_quote(source_snapshot['policy'])}",
            f"source_snapshot_captured_at: {yaml_quote(source_snapshot['capture_completed_at'])}",
            f"source_snapshot_bytes: {source_snapshot['captured_size_bytes']}",
            f"source_snapshot_deferred_tail_bytes: {source_snapshot['deferred_tail_bytes']}",
            f"source_hash_scope: {yaml_quote(hash_scope(source_snapshot))}",
        ]
    return "\n".join(lines)


def render_export_map(records: list[Record], meta: dict[str, Any], title: str) -> str:
    summary = export_summary(records, meta)
    blocks = split_prompt_response_blocks(records)

    parts: list[str] = [
        "## Thread export map",
        "",
        "| Metric | Value |",
        "|---|---:|",
        markdown_table_row(["Thread title", title]),
        markdown_table_row(["Thread created", summary.get("created_at", "")]),
        markdown_table_row(["Thread updated", summary.get("updated_at", "")]),
        markdown_table_row(["Prompts", summary.get("prompt_count", 0)]),
        markdown_table_row(["Responses", summary.get("response_count", 0)]),
        markdown_table_row(["Assistant message records", summary.get("assistant_message_count", 0)]),
        markdown_table_row(["Action records", summary.get("action_record_count", 0)]),
        markdown_table_row(["Edited file cards", summary.get("edited_file_cards", 0)]),
        markdown_table_row(["Created file cards", summary.get("created_file_cards", 0)]),
        markdown_table_row(["Deleted file cards", summary.get("deleted_file_cards", 0)]),
        markdown_table_row(["Models detected", ", ".join(summary.get("models", [])) or "unknown"]),
        markdown_table_row(["History semantics", summary.get("reconstruction_mode", "chronological_source_history")]),
        markdown_table_row(["JSON lines repaired", summary.get("repaired_json_line_count", 0)]),
        markdown_table_row(["Unrecovered parse errors", summary.get("parse_error_count", 0)]),
        markdown_table_row(["Ignored source events", summary.get("ignored_event_count", 0)]),
        markdown_table_row(["Unknown source events", summary.get("unknown_event_count", 0)]),
        markdown_table_row(["Raw source truncation markers", summary.get("source_truncation_markers", 0)]),
        markdown_table_row(["Rendered source truncation markers", summary.get("rendered_source_truncation_markers", 0)]),
        "",
        "### Prompt/response index",
        "",
        f"| # | Prompt timestamp | Response updated | Prompt lines | Prompt {token_field_label()} | Response records | Response lines | Response {token_field_label()} | Actions | Edited | Created | Preview |",
        "|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]

    for block in blocks:
        prompt: Record = block["prompt"]
        response: list[Record] = block["response"]
        last_ts = next((r.timestamp for r in reversed(response) if r.timestamp), "")
        prompt_lines = count_lines(prompt.text)
        prompt_tokens = approx_token_count(prompt.text)
        response_lines = record_line_count(response)
        response_tokens = record_token_count(response)
        actions = sum(1 for r in response if r.kind == "action")
        edited = count_file_cards(response, "Edited file")
        created = count_file_cards(response, "Created file")
        preview = turn_preview(prompt.text)
        parts.append(
            markdown_table_row(
                [
                    block["index"],
                    prompt.timestamp,
                    last_ts,
                    prompt_lines,
                    prompt_tokens,
                    len(response),
                    response_lines,
                    response_tokens,
                    actions,
                    edited,
                    created,
                    preview,
                ]
            )
        )

    parts.append("")
    return "\n".join(parts)


def render_record_stream(records: list[Record]) -> str:
    return "\n\n".join(r.text.rstrip() for r in records if r.text.strip()).rstrip()


def selection_note(source_snapshot: dict[str, Any] | None) -> str:
    selection = (source_snapshot or {}).get('selection')
    if not selection:
        return ''
    if selection.get('mode') == 'turn_interval':
        scope = f"user turns {selection['start_turn']} through {selection['stop_turn']} (inclusive)"
    else:
        scope = 'the native records backing the selected rendered content'
    if source_snapshot.get('cloud_source'):
        return f'> Selection within normalized cloud data: {scope}. Byte mappings refer to that representation.\n\n'
    text = (f'> Native source scope: {scope}. The included JSONL is an exact byte excerpt; '
            'necessary session metadata and turn configuration are labeled as context in the manifest. '
            'The manifest retains original snapshot hashes and byte/line mappings.\n\n')
    if selection.get('embedded_history_record_count'):
        text += ('> Selected compaction records contain embedded historical context. Their original bytes '
                 'are retained and disclosed in the manifest; older turns were not appended separately.\n\n')
    return text


def render_thread_export(
    *,
    records: list[Record],
    title: str,
    source: Path,
    mode: str,
    meta: dict[str, Any],
    session_id: str | None,
    include_frontmatter: bool = True,
    include_map: bool = True,
    fence_turns: bool = False,
    source_sha: str | None = None,
    source_snapshot: dict[str, Any] | None = None,
    show_timestamps: bool = True,
    timestamp_timezone: str = "local",
    progress: Any = None,
) -> str:
    from codex_exporter.timestamps import TimestampFormatter
    timestamps = TimestampFormatter(show_timestamps, timestamp_timezone)
    source_sha = source_sha if source_sha is not None else source_file_sha256(source)
    if progress is not None:
        progress.update(0, total=sum(len(record.text) for record in records),
                        detail="Prepare transcript metadata and turn map")
    summary = export_summary(records, meta)
    parts: list[str] = []

    if include_frontmatter:
        parts.append(
            render_thread_frontmatter(
                title=title,
                session_id=session_id,
                source=source,
                source_sha=source_sha,
                mode=mode,
                summary=summary,
                source_snapshot=source_snapshot,
            )
        )

    parts.extend([f"# {title}", ""])
    if source_snapshot and source_snapshot.get('cloud_source'):
        from codex_exporter.cloud_sources import note
        parts.append(note(source_snapshot))
    if source_snapshot and source_snapshot.get('selection'):
        parts.append(selection_note(source_snapshot))

    if include_map:
        parts.append(render_export_map(records, meta, title))

    parts.extend(["## Transcript", ""])
    blocks = split_prompt_response_blocks(records)
    first_user = next((i for i, rec in enumerate(records) if rec.kind == "message" and rec.role == "user"), len(records))
    preamble = [rec for rec in records[:first_user] if rec.text.strip()]
    if preamble:
        parts.extend(["### Reconstruction / preamble records", "", render_record_stream(preamble), ""])

    completed = sum(len(rec.text) for rec in records[:first_user])
    if progress is not None:
        progress.update(completed, detail="Render transcript turns")
    for block in blocks:
        idx = int(block["index"])
        prompt: Record = block["prompt"]
        response: list[Record] = block["response"]

        prompt_lines = count_lines(prompt.text)
        prompt_tokens = approx_token_count(prompt.text)
        response_lines = record_line_count(response)
        response_tokens = record_token_count(response)
        response_start = next((r.timestamp for r in response if r.timestamp), "")
        response_end = next((r.timestamp for r in reversed(response) if r.timestamp), "")

        parts.extend(
            [
                f"## Turn {idx:03d}",
                "",
                timestamps.markdown(prompt.timestamp).rstrip(),
                "",
                f"### Prompt {idx:03d}",
                "",
                "| Field | Value |",
                "|---|---:|",
                markdown_table_row(["Role", prompt.role]),
                markdown_table_row(["Timestamp", prompt.timestamp]),
                markdown_table_row(["Lines", prompt_lines]),
                markdown_table_row([token_field_label().capitalize(), prompt_tokens]),
                "",
            ]
        )

        if fence_turns:
            parts.append(fenced_block(prompt.text.rstrip(), "md"))
        else:
            parts.append(prompt.text.rstrip())

        parts.extend(
            [
                "",
                f"### Response {idx:03d}",
                "",
                timestamps.markdown(response_start).rstrip(),
                "",
                "| Field | Value |",
                "|---|---:|",
                markdown_table_row(["Started", response_start]),
                markdown_table_row(["Updated", response_end]),
                markdown_table_row(["Records", len(response)]),
                markdown_table_row(["Assistant messages", sum(1 for r in response if r.kind == "message" and r.role == "assistant")]),
                markdown_table_row(["Action records", sum(1 for r in response if r.kind == "action")]),
                markdown_table_row(["Edited file cards", count_file_cards(response, "Edited file")]),
                markdown_table_row(["Created file cards", count_file_cards(response, "Created file")]),
                markdown_table_row(["Lines", response_lines]),
                markdown_table_row([token_field_label().capitalize(), response_tokens]),
                "",
            ]
        )

        response_text = render_record_stream(response)
        if response_text:
            if fence_turns:
                parts.append(fenced_block(response_text, "md"))
            else:
                parts.append(response_text)

        parts.append("")
        completed += len(prompt.text) + sum(len(rec.text) for rec in response)
        if progress is not None:
            progress.update(completed, detail=f"Rendered turn {idx:,}/{len(blocks):,}")

    if not blocks:
        parts.append("_No prompt/response blocks were extracted from this thread._\n")

    if progress is not None:
        progress.update(phase="finalizing", detail="Assemble rendered transcript")
    return "\n".join(parts).rstrip() + "\n"


def finalize_count_placeholders(text: str, *, progress: Any = None) -> str:
    """Resolve line/token placeholders against the final rendered document.

    The original implementation replaced placeholders once and then counted a
    different string, which could make frontmatter and filename token totals
    disagree. Keeping the untouched template permits a true fixed-point update.
    """
    template = text
    lines = 0
    tokens = 0
    candidate = template
    processed_chars = 0
    for iteration in range(12):
        if progress is not None:
            progress.update(detail=f"Count pass {iteration + 1}; {token_field_label()}; convergence determines remaining passes")
        candidate = (
            template.replace("__CODEX_EXPORT_TOTAL_LINES__", str(lines))
            .replace("__CODEX_EXPORT_TOKEN_COUNT__", str(tokens))
            .replace("__CODEX_EXPORT_APPROX_TOKENS__", str(tokens))
        )
        measured_lines = count_lines(candidate)
        measured_tokens = approx_token_count(candidate)
        processed_chars += len(candidate)
        if progress is not None:
            progress.update(processed_chars)
        if measured_lines == lines and measured_tokens == tokens:
            return candidate
        lines, tokens = measured_lines, measured_tokens
    return (
        template.replace("__CODEX_EXPORT_TOTAL_LINES__", str(lines))
        .replace("__CODEX_EXPORT_TOKEN_COUNT__", str(tokens))
        .replace("__CODEX_EXPORT_APPROX_TOKENS__", str(tokens))
    )


def filename_count_suffix(text: str) -> str:
    info = token_counter_info()
    tokens = approx_token_count(text)
    if info.get("exact_for_encoding"):
        enc = safe_slug(str(info.get("encoding") or "encoding"), max_len=30)
        return f"_{count_lines(text)}lines_{tokens}{enc}_tokens"
    return f"_{count_lines(text)}lines_approx{tokens}tokens"


def mode_descriptor(args: argparse.Namespace) -> str:
    if getattr(args, "_selection_descriptor", None):
        return args._selection_descriptor
    mode = str(args.mode)
    if mode in {"response", "turn"} and getattr(args, "response", None):
        mode = f"{mode}-{int(args.response):04d}"
    elif mode == "message" and getattr(args, "message", None):
        mode = f"message-{int(args.message):04d}"
    elif mode == "range":
        mode = f"range-{int(args.from_message or 1):04d}-{int(args.to_message or 0):04d}"
    if getattr(args, "last_n_turns", None):
        mode += f"-last-{int(args.last_n_turns)}-turns"
    if getattr(args, "live_context", False):
        mode += "-reconstructed-live-context"
    return mode


def render_filename(
    template: str,
    *,
    title: str,
    mode: str,
    session_id: str,
    text: str,
    include_session_short_id: bool,
) -> str:
    info = token_counter_info()
    short = session_id.replace("-", "")[-8:] if session_id else ""
    values = {
        "title": safe_slug(title),
        "mode": safe_slug(mode),
        "stamp": export_stamp(),
        "session_id": safe_slug(session_id, max_len=80),
        "session_short": short,
        "session_short_part": f"_{short}" if include_session_short_id and short else "",
        "lines": count_lines(text),
        "tokens": approx_token_count(text),
        "token_method": safe_slug(str(info.get("method") or "unknown"), max_len=30),
        "token_encoding": safe_slug(str(info.get("encoding") or "none"), max_len=30),
        "counts": filename_count_suffix(text),
    }
    try:
        name = template.format_map(values)
    except KeyError as exc:
        raise RuntimeError(f"Unknown filename-template placeholder: {exc.args[0]}") from exc
    name = re.sub(r'[<>:"/\\|?*\x00-\x1F]', "_", name).strip(" .")
    if not name.lower().endswith(".md"):
        name += ".md"
    if len(name) > 240:
        stem, suffix = Path(name).stem, Path(name).suffix
        name = stem[: 240 - len(suffix)] + suffix
    return name


def resolve_collision(path: Path, policy: str) -> Path | None:
    if not path.exists() or policy == "overwrite":
        return path
    if policy == "skip":
        return None
    if policy == "error":
        raise FileExistsError(f"Output already exists: {path}")
    if policy != "rename":
        raise ValueError(f"Unknown collision policy: {policy}")
    for index in range(2, 100_000):
        candidate = path.with_name(f"{path.stem}-{index}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"Could not find a collision-free name for {path}")


def counter_to_dict(value: Any) -> dict[str, int]:
    if isinstance(value, Counter):
        return dict(sorted(value.items()))
    if isinstance(value, dict):
        return {str(k): int(v) for k, v in sorted(value.items())}
    return {}


def build_manifest(
    *,
    source: Path,
    output: Path | None,
    session_id: str,
    title: str,
    mode: str,
    records: list[Record],
    meta: dict[str, Any],
    text: str,
    redacted: bool,
    source_sha: str | None = None,
    source_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    summary = export_summary(records, meta)
    manifest = {
        "schema_version": 1,
        "exporter_version": __version__,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "source": {
            "path": str(source),
            "sha256": source_sha if source_sha is not None else source_file_sha256(source),
            "session_id": session_id,
            "event_count": meta.get("_source_event_count", 0),
        },
        "output": {
            "path": str(output) if output else None,
            "title": title,
            "mode": mode,
            "lines": count_lines(text),
            "token_count": approx_token_count(text),
            "token_counter": token_counter_info(),
            "redacted": redacted,
        },
        "history": {
            "semantics": meta.get("_reconstruction_mode", "chronological_source_history"),
            "compactions_applied": meta.get("_compactions_applied", 0),
            "rollbacks_applied": meta.get("_rollbacks_applied", 0),
        },
        "records": {
            "rendered": len(records),
            "recognized_event_types": counter_to_dict(meta.get("_recognized_event_types")),
            "ignored_event_types": counter_to_dict(meta.get("_ignored_event_types")),
            "ignored_event_reasons": counter_to_dict(meta.get("_ignored_event_reasons")),
            "unknown_event_types": counter_to_dict(meta.get("_unknown_event_types")),
            "cleaned": counter_to_dict(_RUNTIME_AUDIT.get("cleaned")),
            "summarized": counter_to_dict(_RUNTIME_AUDIT.get("summarized")),
            "redacted": counter_to_dict(_RUNTIME_AUDIT.get("redacted")),
        },
        "integrity": {
            "parse_error_count": len(meta.get("_parse_errors", [])),
            "parse_errors": meta.get("_parse_errors", []),
            "repaired_json_line_count": len(meta.get("_repaired_json_lines", [])),
            "repaired_json_lines": meta.get("_repaired_json_lines", []),
            "raw_source_truncation_marker_count": int(meta.get("_raw_source_truncation_marker_count", 0)),
            "raw_source_truncation_tokens_reported": int(meta.get("_raw_source_truncation_tokens_reported", 0)),
            "extracted_source_truncation_marker_count": int(_RUNTIME_AUDIT.get("source_truncation_markers", 0)),
            "extracted_source_truncation_tokens_reported": int(_RUNTIME_AUDIT.get("source_truncation_tokens_reported", 0)),
            "rendered_source_truncation_marker_count": summary.get("rendered_source_truncation_markers", 0),
            "rendered_source_truncation_tokens_reported": summary.get("rendered_source_truncation_tokens_reported", 0),
        },
        "content_summary": summary,
    }
    if source_snapshot:
        from codex_exporter.cloud_sources import hash_scope
        manifest['source_snapshot'] = source_snapshot
        if source_snapshot.get('cloud_source'):
            manifest['text_fidelity'] = 'Rendered view of the normalized cloud JSONL. See source_snapshot.cloud_source.'
        manifest['source']['encoding'] = source_snapshot['source_encoding']
        manifest['source']['sha256_scope'] = hash_scope(source_snapshot)
        manifest['source']['captured_size_bytes'] = source_snapshot['captured_size_bytes']
    return manifest


def write_manifest(manifest: dict[str, Any], output_path: Path | None, explicit_path: Path | None = None) -> Path | None:
    if explicit_path:
        path = explicit_path
    elif output_path:
        path = output_path.with_suffix(".manifest.json")
    else:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    return path


def report_event_audit(meta: dict[str, Any], *, settings=None) -> None:
    from codex_exporter.display import DisplaySettings, sort_rows, print_listing
    settings = settings or DisplaySettings()
    rows = [{'event': name, 'count': count, 'status': label}
            for label, key in (('recognized', '_recognized_event_types'),
                               ('ignored', '_ignored_event_types'), ('unknown', '_unknown_event_types'))
            for name, count in counter_to_dict(meta.get(key)).items()]
    rows = sort_rows(rows, kind='events', sort=settings.sort, order=settings.sort_order)
    lines = ['Event audit:', '| status | count | event schema |', '|---|---:|---|']
    lines.extend(f"| {row['status']} | {row['count']:,} | {row['event']} |" for row in rows)
    print_listing(lines, settings=settings, title='Event audit', output_stream=sys.stderr)


def parse_session(
    path: Path,
    *,
    include_actions: bool,
    include_reasoning_summaries: bool = False,
    reconstruct_live_context: bool = False,
    tool_outputs: str,
    max_tool_chars: int,
    strip: bool,
    max_line_chars: int,
    max_repeated_lines: int,
    progress: Any = None,
) -> tuple[list[Record], dict[str, Any]]:
    records: list[Record] = []
    meta: dict[str, Any] = {
        "_recognized_event_types": Counter(),
        "_ignored_event_types": Counter(),
        "_ignored_event_reasons": Counter(),
        "_unknown_event_types": Counter(),
        "_repaired_json_lines": [],
        "_parse_errors": [],
        "_compactions_applied": 0,
        "_rollbacks_applied": 0,
        "_reconstruction_mode": "reconstructed_live_context" if reconstruct_live_context else "chronological_source_history",
        "_raw_source_truncation_marker_count": 0,
        "_raw_source_truncation_tokens_reported": 0,
    }
    last_key: tuple[str, str, str] | None = None
    seq = 0

    with open_rollout_text(path) as f:
        for seq, line in enumerate(f, 1):
            if progress is not None:
                progress.update(seq - 1)
            if not line.strip():
                continue
            meta["_source_event_count"] = int(meta.get("_source_event_count", 0)) + 1
            raw_truncation_matches = list(SOURCE_TRUNCATION_RE.finditer(line))
            if raw_truncation_matches:
                meta["_raw_source_truncation_marker_count"] += len(raw_truncation_matches)
                meta["_raw_source_truncation_tokens_reported"] += sum(int(match.group("count").replace(",", "")) for match in raw_truncation_matches)
            obj, status = parse_jsonl_line(line)
            if obj is None:
                last_key = None
                meta["_parse_errors"].append({
                    "line": seq,
                    "error": status.get("error") or status.get("original_error") or "unknown parse error",
                    "sha256": hashlib.sha256(line.encode("utf-8", errors="replace")).hexdigest(),
                    "preview": line[:240].rstrip(),
                })
                continue
            if status.get("status") != "exact":
                meta["_repaired_json_lines"].append({
                    "line": seq,
                    "repair": status.get("status"),
                    "repair_count": status.get("repairs", 0),
                    "original_error": status.get("original_error", ""),
                })

            update_session_metadata_from_event(meta, obj)
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            top_type = str(obj.get("type") or "")
            payload_type = str(payload.get("type") or "")
            key_name = event_key(obj)

            if obj.get("type") == "session_meta" and isinstance(payload, dict):
                # Retain stable session metadata but do not let arbitrary nested values
                # overwrite exporter-internal audit keys.
                for k, value in payload.items():
                    if not str(k).startswith("_"):
                        meta[k] = value

            if reconstruct_live_context and top_type == "compacted":
                history = payload.get("replacement_history")
                if isinstance(history, list) and history:
                    records = records_from_replacement_history(
                        history,
                        timestamp=get_timestamp(obj),
                        include_actions=include_actions,
                        include_reasoning_summaries=include_reasoning_summaries,
                        tool_outputs=tool_outputs,
                        max_tool_chars=max_tool_chars,
                        strip=strip,
                        max_line_chars=max_line_chars,
                        max_repeated_lines=max_repeated_lines,
                    )
                    records.insert(0, Record(
                        "note",
                        "system",
                        "[RECONSTRUCTED LIVE CONTEXT: derived from Codex replacement_history; not an exact byte-for-byte model prompt]",
                        get_timestamp(obj),
                        "reconstruction_marker",
                        seq,
                    ))
                    meta["_compactions_applied"] = int(meta.get("_compactions_applied", 0)) + 1
                    meta["_recognized_event_types"][key_name] += 1
                    last_key = None
                    continue

            if reconstruct_live_context and payload_type == "thread_rolled_back":
                try:
                    num_turns = int(payload.get("num_turns") or 0)
                except Exception:
                    num_turns = 0
                records = apply_rollback_to_records(records, num_turns)
                records.append(Record(
                    "note",
                    "system",
                    f"[RECONSTRUCTED ROLLBACK: removed {num_turns} turn(s) according to thread_rolled_back; reconstruction is approximate]",
                    get_timestamp(obj),
                    "rollback_marker",
                    seq,
                ))
                meta["_rollbacks_applied"] = int(meta.get("_rollbacks_applied", 0)) + 1
                meta["_recognized_event_types"][key_name] += 1
                last_key = None
                continue

            rec = classify_record(
                obj,
                seq=seq,
                include_actions=include_actions,
                include_reasoning_summaries=include_reasoning_summaries,
                tool_outputs=tool_outputs,
                max_tool_chars=max_tool_chars,
                strip=strip,
                max_line_chars=max_line_chars,
                max_repeated_lines=max_repeated_lines,
            )
            if not rec or not rec.text.strip():
                reason = known_ignored_reason(obj, include_reasoning_summaries, include_actions=include_actions)
                meta["_ignored_event_types"][key_name] += 1
                meta["_ignored_event_reasons"][reason] += 1
                if reason == "unrecognized_schema":
                    meta["_unknown_event_types"][key_name] += 1
                if reason not in {"metadata_only", "telemetry_token_count", "configuration_metadata"}:
                    last_key = None
                continue

            meta["_recognized_event_types"][key_name] += 1
            key = (rec.kind, rec.role, rec.text)
            if key == last_key and records and same_record_occurrence(records[-1], rec):
                merge_record_provenance(records[-1], rec)
                audit_increment("cleaned", "adjacent_duplicate_record", 1)
                continue
            last_key = key
            records.append(rec)

    # Keep the returned/public metadata shape unchanged and release membership
    # caches once the source pass is finished. This is one linear pass per bucket.
    for key, bucket in tuple(meta.items()):
        if isinstance(bucket, _UniqueMetadataValues):
            meta[key] = list(bucket)
    meta["_parse_error_count"] = len(meta["_parse_errors"])
    meta["_repaired_json_line_count"] = len(meta["_repaired_json_lines"])
    if progress is not None:
        progress.update(seq, phase="finalizing", detail=f"{seq:,} source records parsed; resolving action details")
    return post_process_records(records), meta


def read_session_index_title(session_id: str) -> str:
    return read_all_session_index_titles().get(session_id.lower(), "")


def read_jsonl_set_thread_title(session_id: str) -> str:
    """Read the title argument from the most recent set_thread_title tool call in the JSONL."""
    from pathlib import Path
    home = codex_home()
    sessions_dir = home / "sessions"
    # find the JSONL for this session_id
    for p in list(sessions_dir.rglob(f"*{session_id}*.jsonl")) + list(sessions_dir.rglob(f"*{session_id}*.jsonl.zst")):
        if p.name.endswith((".jsonl", ".jsonl.zst")) and not p.name.endswith(".bak"):
            last_title = ""
            try:
                with open_rollout_text(p) as f:
                    for line in f:
                        if "set_thread_title" not in line:
                            continue
                        try:
                            obj = json.loads(line)
                            # walk for {"name":"set_thread_title", ...} or {"function":"set_thread_title", ...}
                            for candidate in walk_json_values(obj):
                                if not isinstance(candidate, dict):
                                    continue
                                fn = candidate.get("name") or candidate.get("function") or ""
                                if str(fn).lower() == "set_thread_title":
                                    args = candidate.get("arguments") or candidate.get("input") or candidate.get("parameters") or {}
                                    if isinstance(args, str):
                                        args = json.loads(args)
                                    t = args.get("title") or args.get("name") or ""
                                    if isinstance(t, str) and t.strip():
                                        last_title = t.strip()
                        except Exception:
                            continue
            except Exception:
                pass
            if last_title:
                return last_title
    return ""


@lru_cache(maxsize=1)
def read_all_sqlite_titles() -> dict[str, str]:
    """Load app-owned session titles once per process from known Codex state DBs."""
    home = codex_home()
    titles: dict[str, str] = {}
    for db in (home / "state_5.sqlite", home / "state.sqlite", home / "codex.db"):
        if not db.exists():
            continue
        con = None
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1.0)
            con.execute("pragma query_only=on")
            tables = [str(row[0]) for row in con.execute("select name from sqlite_master where type='table'")]
            tables.sort(key=lambda name: (name.lower() not in {"threads", "sessions"}, name.lower()))
            for table in tables:
                columns = [str(row[1]) for row in con.execute(f'pragma table_info("{table}")')]
                id_columns = [c for c in columns if c.lower() in {"id", "thread_id", "session_id", "uuid"}]
                title_columns = [c for c in columns if c.lower() in {"title", "thread_title", "thread_name", "name"}]
                for id_column in id_columns:
                    for title_column in title_columns:
                        try:
                            query = f'select "{id_column}", "{title_column}" from "{table}" where "{title_column}" is not null'
                            for raw_id, raw_title in con.execute(query):
                                if not isinstance(raw_id, str) or not isinstance(raw_title, str):
                                    continue
                                sid = raw_id.strip()
                                title = raw_title.strip()
                                if SESSION_ID_RE.fullmatch(sid) and title and len(title) <= 300:
                                    titles.setdefault(sid.lower(), title)
                        except sqlite3.Error:
                            continue
        except sqlite3.Error:
            continue
        finally:
            if con is not None:
                con.close()
    return titles


def read_sqlite_title(session_id: str) -> str:
    return read_all_sqlite_titles().get(session_id.lower(), "")


@lru_cache(maxsize=1)
def read_all_session_index_titles() -> dict[str, str]:
    titles: dict[str, str] = {}
    home = codex_home()
    for index_path in (home / "session_index.jsonl", home / "sessions" / "session_index.jsonl"):
        if not index_path.exists():
            continue
        try:
            with index_path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    obj, _status = parse_jsonl_line(line)
                    if not isinstance(obj, dict):
                        continue
                    sid = obj.get("id") or obj.get("session_id") or obj.get("thread_id")
                    if not isinstance(sid, str) or not SESSION_ID_RE.fullmatch(sid.strip()):
                        continue
                    for key in ("title", "thread_title", "thread_name", "name"):
                        value = obj.get(key)
                        if isinstance(value, str) and value.strip():
                            titles[sid.strip().lower()] = value.strip()
                            break
        except OSError:
            continue
    return titles

def normalize_title(value: str) -> str:
    value = re.sub(r"^\s*#{1,6}\s+", "", value.strip())
    value = re.sub(r"\s+", " ", value).strip()
    return value[:200]


def discover_title(records: list[Record], meta: dict[str, Any], override: str | None, session_id: str | None) -> str:
    if override and override.strip():
        return normalize_title(override)

    # Canonical, mutable app-owned title stores take precedence over prompt-derived
    # guesses. This prevents a long first prompt from replacing a manually renamed
    # Codex thread title.
    if session_id:
        for fn in (read_session_index_title, read_sqlite_title, read_jsonl_set_thread_title):
            title = fn(session_id)
            if title:
                return normalize_title(title)

    for key in ("title", "thread_title", "thread_name", "name"):
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            return normalize_title(value)

    for rec in records:
        if rec.kind == "message" and rec.role == "user" and rec.text.strip():
            return normalize_title(rec.text.strip().splitlines()[0])[:80]

    return normalize_title(str(meta.get("id") or session_id or "codex_thread"))


def select_last_n_turns(records: list[Record], count: int | None) -> list[Record]:
    if count is None:
        return records
    if count < 1:
        raise RuntimeError("--last-n-turns must be >= 1")
    blocks = split_prompt_response_blocks(records)
    if not blocks or count >= len(blocks):
        return records
    return records[blocks[-count]["start"] :]


def response_block_records(records: list[Record], response_index: int, *, include_prompt: bool) -> list[Record]:
    blocks = split_prompt_response_blocks(records)
    if response_index < 1 or response_index > len(blocks):
        raise RuntimeError(f"--response must be 1..{len(blocks)}")
    block = blocks[response_index - 1]
    out: list[Record] = []
    if include_prompt:
        out.append(block["prompt"])
    out.extend(block["response"])
    return out


def choose_records(records: list[Record], args: argparse.Namespace) -> list[Record]:
    messages = [r for r in records if r.kind == "message"]
    assistants = [r for r in records if r.kind == "message" and r.role == "assistant"]
    actions = [r for r in records if r.kind == "action"]

    if args.mode == "thread":
        return records

    if args.mode == "response":
        if args.response is None:
            raise RuntimeError("--response N is required with --mode response")
        return response_block_records(records, args.response, include_prompt=False)

    if args.mode == "turn":
        if args.response is None:
            raise RuntimeError("--response N is required with --mode turn")
        return response_block_records(records, args.response, include_prompt=True)

    if args.mode == "last-response":
        last_user_idx = None
        for i, rec in enumerate(records):
            if rec.kind == "message" and rec.role == "user":
                last_user_idx = i
        selected = records[last_user_idx + 1 :] if last_user_idx is not None else records
        return [r for r in selected if r.role != "user"]

    if args.mode == "last-assistant":
        if not assistants:
            raise RuntimeError("No assistant message found in transcript.")
        return [assistants[-1]]

    if args.mode == "last-substantial":
        for rec in reversed(assistants):
            if len(rec.text.strip()) >= args.min_chars:
                return [rec]
        if assistants:
            return [assistants[-1]]
        raise RuntimeError("No assistant message found in transcript.")

    if args.mode == "message":
        if args.message is None:
            raise RuntimeError("--message N is required with --mode message")
        if args.message < 1 or args.message > len(messages):
            raise RuntimeError(f"--message must be 1..{len(messages)}")
        return [messages[args.message - 1]]

    if args.mode == "range":
        start = args.from_message if args.from_message is not None else 1
        end = args.to_message if args.to_message is not None else len(messages)
        if start < 1 or end > len(messages) or start > end:
            raise RuntimeError(f"Invalid message range. Valid range is 1..{len(messages)}")
        return messages[start - 1 : end]

    if args.mode == "chat":
        return messages

    if args.mode == "chat-actions":
        return records

    if args.mode == "actions":
        return actions

    raise RuntimeError(f"Unknown mode: {args.mode}")


def compact_session_cell(value: str, *, limit: int = 140) -> str:
    """Keep session listings as single-line Markdown even for multi-MB prompt titles.

    Full source titles remain accessible through --audit-sessions and in the
    original SQLite catalog; a listing is an index, not an archival export.
    """
    display = re.sub(r"\s+", " ", str(value or "")).strip()
    display = ''.join(c for c in display if c.isprintable())
    if len(display) > limit:
        display = display[:limit - 1].rstrip() + "…"
    return display.replace("|", "\\|")


def print_session_list(*, full_titles: bool = False, settings=None, json_output: bool = False,
                       rows=None, group_by='none', group_sort='project:asc', exact_case=False,
                       expanded=False) -> list[dict[str, Any]]:
    from codex_exporter.display import DisplaySettings, sort_rows, print_listing
    from codex_exporter.session_catalog import group_rows
    settings = settings or DisplaySettings()
    rows = sort_rows(list_session_descriptors() if rows is None else rows, kind='sessions',
                     sort=settings.sort, order=settings.sort_order)
    groups = group_rows(rows, group_by=group_by, group_sort=group_sort, exact_case=exact_case)
    if group_by != 'none':
        rows = [{**r, 'group': name, 'group_count': len(items)}
                for name, items in groups for r in items]
    if json_output:
        print(json.dumps(rows, ensure_ascii=False, default=str))
        return rows
    headers = ["| # | session_id | size | modified | project | archived | title |",
               "|---:|---|---:|---|---|---|---|"]
    if expanded:
        headers[0] += ' origin | role | status |'
        headers[1] += '---|---|---|'
    lines = []
    index = 0
    for group, members in groups:
        if group_by != 'none':
            size = (human_size(sum(r['size'] for r in members)) if all(r.get('size_known', True)
                    for r in members) else 'size unknown')
            unit = 'session' if len(members) == 1 else 'sessions'
            lines.extend([f"### {compact_session_cell(group, limit=300)} ({len(members):,} {unit}, {size})", ""])
        lines.extend(headers)
        for row in members:
            index += 1
            title = compact_session_cell(str(row['title']), limit=1000000 if full_titles else 140)
            project = compact_session_cell(str(row['project']), limit=140)
            missing = ' [ROLLOUT MISSING]' if row.get('missing_rollout') else ''
            size = human_size(row['size']) if row.get('size_known', True) else 'unknown'
            sid = compact_session_cell(row['session_id'], limit=200)
            extra = f" {row['origin']} | {row['role']} | {row['status']} |" if expanded else ''
            lines.append(f"| {index} | {sid} | {size} | {row['modified']} | {project} | {str(row['archived']).lower()} | {title}{missing} |{extra}")
        if group_by != 'none':
            lines.append('')
    print_listing(lines if rows else ['_No matching Codex sessions._'], settings=settings, title='Codex sessions')
    return rows


def print_message_list(records: list[Record], *, settings=None, json_output: bool = False) -> list[dict[str, Any]]:
    from codex_exporter.display import DisplaySettings, sort_rows, print_listing
    settings = settings or DisplaySettings()
    rows = [{'index': i, 'role': rec.role, 'timestamp': rec.timestamp, 'chars': len(rec.text),
             'preview': compact_session_cell(rec.text, limit=120), 'line': rec.seq}
            for i, rec in enumerate((r for r in records if r.kind == 'message'), 1)]
    rows = sort_rows(rows, kind='messages', sort=settings.sort, order=settings.sort_order)
    if not json_output:
        lines = ["| # | role | timestamp | chars | preview |", "|---:|---|---|---:|---|"]
        lines.extend(f"| {r['index']} | {r['role']} | {r['timestamp']} | {r['chars']:,} | {r['preview']} |" for r in rows)
        print_listing(lines, settings=settings, title='Messages (original message numbers)')
    return rows


def print_response_list(records: list[Record], *, settings=None, json_output: bool = False, turn_index=None) -> list[dict[str, Any]]:
    from codex_exporter.display import DisplaySettings, sort_rows, print_listing
    settings = settings or DisplaySettings()
    rows = []
    for block in split_prompt_response_blocks(records, turn_index=turn_index):
        response = block['response']
        preview = next((r.text.strip().splitlines()[0] for r in response
                        if r.kind == 'message' and r.role == 'assistant' and r.text.strip()), '')
        rows.append({'index': block['index'], 'user_message': block['index'], 'records': len(response),
            'assistant_chars': sum(len(r.text) for r in response if r.kind == 'message' and r.role == 'assistant'),
            'lines': record_line_count(response), 'tokens': record_token_count(response),
            'actions': sum(r.kind == 'action' for r in response),
            'edited': count_file_cards(response, 'Edited file'), 'created': count_file_cards(response, 'Created file'),
            'timestamp': block['prompt'].timestamp, 'preview': compact_session_cell(preview, limit=100)})
    rows = sort_rows(rows, kind='responses', sort=settings.sort, order=settings.sort_order)
    if not json_output:
        lines = [f"| response | user message # | records | assistant chars | response lines | {token_field_label()} | action records | edited | created | first assistant preview |",
                 "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|"]
        lines.extend(f"| {r['index']} | {r['user_message']} | {r['records']} | {r['assistant_chars']:,} | {r['lines']:,} | {r['tokens']:,} | {r['actions']:,} | {r['edited']:,} | {r['created']:,} | {r['preview']} |" for r in rows)
        print_listing(lines, settings=settings, title='Responses (original response numbers)')
    return rows


def render_record(rec: Record, index: int | None, plain: bool, ui_style: bool, *, timestamps=None) -> str:
    from codex_exporter.timestamps import TimestampFormatter
    formatter = timestamps or TimestampFormatter()
    stamp = formatter.markdown(rec.timestamp)
    if plain or ui_style:
        return stamp + rec.text.rstrip()
    heading_role = rec.role.capitalize()
    idx = f"{index}. " if index is not None else ""
    return f"## {idx}{heading_role}\n\n{stamp}{rec.text.rstrip()}"


def render_export(records: list[Record], title: str, source: Path, mode: str, plain: bool, ui_style: bool, include_meta: bool, *, source_sha: str | None = None, show_timestamps: bool = True, timestamp_timezone: str = 'local', progress: Any = None) -> str:
    from codex_exporter.timestamps import TimestampFormatter
    timestamps = TimestampFormatter(show_timestamps, timestamp_timezone)
    completed = 0
    if progress is not None:
        progress.update(0, total=sum(len(record.text) for record in records))
    if plain or ui_style:
        rendered: list[str] = []
        for rec in records:
            if rec.text.strip():
                rendered.append(render_record(rec, None, plain, ui_style, timestamps=timestamps))
            completed += len(rec.text)
            if progress is not None:
                progress.update(completed)
        if progress is not None:
            progress.update(phase="finalizing", detail="Assemble rendered text")
        return "\n\n".join(rendered).rstrip() + "\n"
    parts: list[str] = [f"# {title}", ""]
    if include_meta:
        sha = source_sha if source_sha is not None else source_file_sha256(source)
        parts.extend([
            "## Export metadata",
            f"- Source JSONL: `{source}`",
            f"- Source SHA256: `{sha}`",
            f"- Mode: `{mode}`",
            f"- Token count method: `{token_counter_info().get('method')}`",
            f"- Token encoding: `{token_counter_info().get('encoding')}`",
            f"- Exported: `{datetime.now().isoformat(timespec='seconds')}`", "",
        ])
    for i, rec in enumerate(records, 1):
        parts.append(render_record(rec, i, plain=False, ui_style=False, timestamps=timestamps))
        parts.append("")
        completed += len(rec.text)
        if progress is not None:
            progress.update(completed)
    if progress is not None:
        progress.update(phase="finalizing", detail="Assemble rendered text")
    return "\n".join(parts).rstrip() + "\n"


def write_rendered_text(path: Path, text: str, *, progress: Any = None) -> None:
    """Write bounded Unicode chunks, retaining exact LF output and measured work."""
    if progress is not None:
        progress.update(0, total=len(text))
    with path.open('w', encoding='utf-8', newline='\n') as output:
        for offset in range(0, len(text), 1024 * 1024):
            chunk = text[offset:offset + 1024 * 1024]
            output.write(chunk)
            if progress is not None:
                progress.update(offset + len(chunk))
        if progress is not None:
            progress.update(phase='finalizing', detail='Flush rendered text')


def wrap_markdown(text: str, title: str | None = None) -> str:
    body = text.rstrip()
    header = f"# {title}\n\n" if title else ""
    ticks = "`" * max(4, max_backtick_run(body) + 1)
    return f"{header}{ticks}md\n{body}\n{ticks}\n"


def set_windows_clipboard_unicode(text: str) -> None:
    """Set Windows clipboard as CF_UNICODETEXT with 64-bit-safe ctypes prototypes.

    The earlier implementation relied on ctypes default int return values. On
    64-bit Python that can truncate HGLOBAL/HANDLE values, which explains the
    user's observed mismatch where the file was clean but Get-Clipboard still
    returned stale/mojibake text. This version retries OpenClipboard, uses
    pointer-sized restypes/argtypes, and verifies the clipboard text after set.
    """
    import time

    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_bool
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p

    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_bool
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = ctypes.c_bool
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.GetClipboardData.argtypes = [ctypes.c_uint]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = ctypes.c_bool

    raw = (text + "\0").encode("utf-16-le")
    h_global = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(raw))
    if not h_global:
        raise OSError("GlobalAlloc failed")

    locked = kernel32.GlobalLock(h_global)
    if not locked:
        kernel32.GlobalFree(h_global)
        raise OSError("GlobalLock failed")
    try:
        ctypes.memmove(locked, raw, len(raw))
    finally:
        kernel32.GlobalUnlock(h_global)

    opened = False
    for _ in range(20):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.05)

    if not opened:
        kernel32.GlobalFree(h_global)
        raise OSError("OpenClipboard failed after retries")

    try:
        if not user32.EmptyClipboard():
            kernel32.GlobalFree(h_global)
            raise OSError("EmptyClipboard failed")
        if not user32.SetClipboardData(CF_UNICODETEXT, h_global):
            kernel32.GlobalFree(h_global)
            raise OSError("SetClipboardData failed")
        h_global = None  # Clipboard owns the handle now.
    finally:
        user32.CloseClipboard()

    # Verify by reading back from CF_UNICODETEXT. This catches stale clipboard
    # ownership/content bugs immediately instead of silently leaving old text.
    verify_windows_clipboard_unicode(text)


def verify_windows_clipboard_unicode(expected: str) -> None:
    CF_UNICODETEXT = 13
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_bool
    user32.GetClipboardData.argtypes = [ctypes.c_uint]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = ctypes.c_bool
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_bool

    if not user32.OpenClipboard(None):
        raise OSError("OpenClipboard failed during verification")
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            raise OSError("GetClipboardData(CF_UNICODETEXT) failed during verification")
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            raise OSError("GlobalLock clipboard handle failed during verification")
        try:
            actual = ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()

    if actual != expected:
        raise OSError(
            f"Clipboard verification failed: expected {len(expected):,} chars, got {len(actual):,} chars"
        )


def copy_to_clipboard(text: str) -> None:
    if os.name == "nt":
        set_windows_clipboard_unicode(text)
    elif sys.platform == "darwin":
        subprocess.run(["pbcopy"], input=text, text=True, encoding="utf-8", check=True)
    else:
        for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
            try:
                subprocess.run(cmd, input=text, text=True, encoding="utf-8", check=True)
                return
            except Exception:
                pass
        raise RuntimeError("No supported clipboard command found.")



def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{int(value)}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{size}B"


def session_head_metadata(path: Path, max_events: int = 80) -> dict[str, Any]:
    out: dict[str, Any] = {}
    try:
        with open_rollout_text(path) as handle:
            budget = 1024 * 1024
            for _ in range(max_events):
                line = handle.readline(budget)
                if not line or len(line) >= budget:
                    break
                budget -= len(line)
                obj, _ = parse_jsonl_line(line)
                if not isinstance(obj, dict):
                    continue
                payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                if obj.get('type') == 'session_meta':
                    for field in ('thread_source', 'source', 'parent_thread_id', 'project_id'):
                        if payload.get(field):
                            out[field] = payload[field]
                for candidate in (obj, payload):
                    for key in ("cwd", "working_directory", "workspace", "project", "source", "originator"):
                        value = candidate.get(key)
                        if isinstance(value, str) and value.strip() and key not in out:
                            out[key] = value.strip()
                    for key in ("title", "thread_title", "thread_name", "name"):
                        value = candidate.get(key)
                        if isinstance(value, str) and value.strip() and "title" not in out:
                            out["title"] = value.strip()
                if out.get('cwd') and out.get('title') and out.get('source'):
                    break
    except (OSError, RuntimeError):
        pass
    return out


def session_descriptor(path: Path, title_map: dict[str, str] | None = None) -> dict[str, Any]:
    sid = parse_session_id_from_name(path)
    stat = path.stat()
    head = session_head_metadata(path)
    title = ""
    if sid:
        title = (
            (title_map or {}).get(sid.lower(), "")
            or read_session_index_title(sid)
            or read_sqlite_title(sid)
            or str(head.get("title") or "")
        )
    cwd = str(head.get("cwd") or head.get("working_directory") or head.get("workspace") or "")
    project = Path(cwd).name if cwd else ""
    return {
        "path": path,
        "session_id": sid or path.stem,
        "size": stat.st_size,
        "mtime": stat.st_mtime,
        "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
        "title": title,
        "cwd": cwd,
        "project": project,
        "archived": "archived_sessions" in path.parts,
    }


def list_session_descriptors(*, projects=(), exact_case=False) -> list[dict[str, Any]]:
    """Prefer authoritative SQLite thread metadata; show missing-rollout rows."""
    from codex_exporter.modern import discover
    rows = discover(codex_home())
    if projects:
        from codex_exporter.session_catalog import annotate_local, filter_rows
        # Exclude known unrelated workspaces before opening fallback rollout headers.
        candidates = filter_rows((annotate_local(r) for r in rows if r['cwd']), projects=projects,
                                 exact_case=exact_case)
        allowed = {r['session_id'] for r in candidates}
        rows = [r for r in rows if not r['cwd'] or r['session_id'] in allowed]
    titles = read_all_session_index_titles()
    for row in rows:
        # Append-only session index carries the latest deliberate rename.
        row['title'] = titles.get(row['session_id'], '') or row.get('title', '')
        if row['path'] is not None and (not row.get('title') or not row.get('cwd') or
                                        not (row.get('thread_source') or row.get('source_kind'))):
            head = session_head_metadata(row['path'], max_events=8)
            row['title'] = row.get('title') or str(head.get('title') or '')
            row['thread_source'] = row.get('thread_source') or head.get('thread_source') or head.get('source') or ''
            row['parent_thread_id'] = row.get('parent_thread_id') or head.get('parent_thread_id') or ''
            row['project_id'] = row.get('project_id') or head.get('project_id') or ''
            row['cwd'] = row.get('cwd') or str(head.get('cwd') or head.get('working_directory') or '')
            row['project'] = row['cwd'].replace('\\', '/').rstrip('/').split('/')[-1]
        row['modified'] = datetime.fromtimestamp(row['mtime']).isoformat(timespec='seconds') if row['mtime'] else ''
    return rows


def _browser_selection(raw: str, upper: int) -> list[int]:
    selected: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            first, last = part.split("-", 1)
            selected.update(range(int(first), int(last) + 1))
        else:
            selected.add(int(part))
    invalid = sorted(value for value in selected if value < 1 or value > upper)
    if invalid:
        raise RuntimeError(f"Invalid browser row(s): {invalid}")
    return sorted(selected)


def _clear_browser_screen() -> None:
    if sys.stdout.isatty():
        print("\033[2J\033[H", end="")


def browse_sessions(**options: Any) -> list[str]:
    """Run the chooser while no progress heartbeat owns the terminal."""
    from codex_exporter.browser import browse_sessions as choose
    return choose(list_session_descriptors, **options)


def resolve_source_paths(args: argparse.Namespace, parser: argparse.ArgumentParser) -> list[tuple[Path, str]]:
    from codex_exporter.modern import discover
    local_catalog = None

    def resolve_local(sid):
        nonlocal local_catalog
        if local_catalog is None:
            local_catalog = discover(codex_home())
        return find_session_file(sid, catalog=local_catalog)

    pairs = [(path, info['thread_id']) for path, info in getattr(args, 'cloud_paths', {}).items()]
    for sid in args.session_id or []:
        pairs.append((resolve_local(sid), sid))
    pairs.extend(args.catalog_paths)
    for path in args.jsonl or []:
        path = path.expanduser().resolve()
        if not path.is_file():
            parser.error(f"JSONL not found: {path}")
        pairs.append((path, parse_session_id_from_name(path)))
    if args.sessions_file:
        for raw in args.sessions_file.read_text(encoding="utf-8").splitlines():
            value = raw.strip()
            if not value or value.startswith("#"):
                continue
            candidate = Path(value).expanduser()
            if candidate.is_file():
                pairs.append((candidate.resolve(), parse_session_id_from_name(candidate)))
            else:
                pairs.append((resolve_local(value), value))
    if args.latest_session:
        path = latest_session_file()
        pairs.append((path, parse_session_id_from_name(path)))
    dedup: dict[str, tuple[Path, str]] = {}
    for path, sid in pairs:
        dedup[os.path.normcase(str(path.resolve()))] = (path, sid)
    result = list(dedup.values())
    if not result:
        parser.error("provide --session-id, --project, --jsonl, --sessions-file, --latest-session, or --browse")
    return result


def _main() -> int:
    configure_utf8_standard_streams()
    ap = argparse.ArgumentParser(
        prog="codex-export",
        description="Export local rollouts, connected Codex histories, ChatGPT links and offline thread snapshots.",
    )
    from codex_exporter import cloud_sources, session_commands
    cloud_sources.add_options(ap)
    session_commands.add_options(ap)
    ap.add_argument("--version", action="version", version=f"codex-export {__version__}")
    ap.add_argument("--session-id", action="append", help="Session UUID; repeat for batch export")
    ap.add_argument("session_ids", nargs="*", help="Optional positional session UUID(s)")
    ap.add_argument("--jsonl", action="append", type=Path, help="Direct JSONL path; repeat for batch export")
    ap.add_argument("--sessions-file", type=Path, help="Text file containing one session UUID or JSONL path per line")
    ap.add_argument("--latest-session", action="store_true")
    ap.add_argument("--list-sessions", action="store_true")
    ap.add_argument("--full-session-titles", action="store_true", help="Show complete single-line titles in session listings (may be very large)")
    ap.add_argument("--browse", action="store_true", help="Optional standard-library terminal browser with multi-select")
    ap.add_argument("--browse-query", default="", help="Initial literal browser search; words are AND matched")
    ap.add_argument("--browse-page-size", type=int, default=None, help="Browser rows per page (default: terminal height)")
    ap.add_argument("--browse-status", choices=['all', 'available', 'live', 'archived', 'missing'], default='all')
    ap.add_argument("--browse-sort", metavar="SPEC", default="recent")
    ap.add_argument("--chatgpt-export", type=Path, metavar="ZIP_DIR_OR_JSON", help="Convert account-export ZIP, extracted directory, conversations.json or numbered shards")
    ap.add_argument("--chatgpt-audit", action="store_true", help="Read-only inventory of account-export conversation shards; no Markdown written")
    ap.add_argument("--chatgpt-id", action="append", default=[], help="Filter account export by conversation ID (repeatable)")
    ap.add_argument("--chatgpt-title-regex", default="", help="Filter account export by conversation title regex")
    ap.add_argument("--chatgpt-project-id", default="", help="Exact project ID; matches only records with an explicit project_id field")
    ap.add_argument("--audit-sessions", action="store_true", help="Reconcile SQLite thread catalog with live/archived rollouts, as JSON")
    ap.add_argument("--fast", dest="fast", action="store_true", default=None, help="Stream full threads with bounded memory")
    ap.add_argument("--no-fast", dest="fast", action="store_false", help="Use original in-memory renderer")
    ap.add_argument("--fast-threshold-mib", type=int, default=128, help="Auto-stream full threads this size or larger (default: 128 MiB)")
    ap.add_argument("--progress", dest="progress", action="store_true", default=None, help="Show real-time progress on stderr")
    ap.add_argument("--no-progress", dest="progress", action="store_false", help="Disable progress")
    ap.add_argument("--progress-style", choices=["auto", "rich", "plain", "json", "off"], default="auto",
                    help="stderr progress: adaptive terminal bars, plain logs, JSON events, or off")
    ap.add_argument("--unknown-events", choices=['report', 'sidecar'], default='report', help="Report unknown schemas, or separately preserve their raw JSONL")

    config_group = ap.add_argument_group("persistent configuration")
    config_group.add_argument("--show-config", action="store_true")
    config_group.add_argument("--print-out-dir", action="store_true")
    config_group.add_argument("--set-default-out-dir", type=Path)
    config_group.add_argument("--choose-default-out-dir", action="store_true")
    config_group.add_argument("--set-filename-template")
    config_group.add_argument("--print-filename-template", action="store_true")
    config_group.add_argument("--reset-filename-template", action="store_true")
    config_group.add_argument("--reset-config", action="store_true")

    ap.add_argument("--mode", choices=["thread", "response", "turn", "last-response", "last-assistant", "last-substantial", "message", "range", "chat", "chat-actions", "actions"], default=None)
    ap.add_argument("--message", type=int)
    ap.add_argument("--response", type=int)
    ap.add_argument("--from-message", type=int)
    ap.add_argument("--to-message", type=int)
    ap.add_argument("--min-chars", type=int, default=1000)
    ap.add_argument("--last-n-turns", "--last", type=int, help="Export the last N user turns and matching native JSONL")
    ap.add_argument("--turn", type=int, help="Export exactly this 1-based user turn (alias for --mode turn --response N)")
    since = ap.add_mutually_exclusive_group()
    since.add_argument("--since", metavar="SELECTOR", help="Inclusive start: turn:N, id:ID, text:WORDS, time:ISO, or literal prompt text")
    since.add_argument("--since-turn", type=int, metavar="N", help="Inclusive 1-based user turn number")
    since.add_argument("--since-id", metavar="ID", help="Inclusive exact turn or user-message ID")
    since.add_argument("--since-text", metavar="WORDS", help="Inclusive case-insensitive literal prompt substring")
    since.add_argument("--since-time", metavar="ISO", help="First user turn at/after an offset-aware ISO timestamp or local date")
    ap.add_argument("--since-occurrence", type=int, metavar="N", help="Choose this 1-based match when text/ID is ambiguous")
    ap.add_argument("--list-turns", action="store_true", help="List stable user-turn anchors, timestamps, IDs and prompt previews")
    ap.add_argument("--live-context", action="store_true", help="Reconstruct active context from compaction and rollback events; explicitly approximate")
    ap.add_argument("--reasoning-summaries", action="store_true", help="Include explicit recorded reasoning summaries; never raw internal reasoning")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--list-responses", action="store_true")
    ap.add_argument("--report-events", action="store_true")
    ap.add_argument("--strict-events", action="store_true", help="Fail if an unrecognized event schema is observed")

    ap.add_argument("--name")
    ap.add_argument("--out-dir", type=Path)
    ap.add_argument("--choose-out-dir", action="store_true")
    ap.add_argument("--remember-out-dir", dest="remember_out_dir", action="store_true", default=True)
    ap.add_argument("--no-remember-out-dir", dest="remember_out_dir", action="store_false")
    ap.add_argument("--save-as", action="store_true", help="Open native Save As dialog; single-session exports only")
    ap.add_argument("--filename-template")
    ap.add_argument("--save-filename-template", action="store_true")
    ap.add_argument("--stable-filenames", action="store_true", help="Use a timestamp-free template and include a short session ID")
    ap.add_argument("--include-session-short-id", action="store_true")
    ap.add_argument("--collision", choices=["rename", "overwrite", "skip", "error"], default="rename")
    ap.add_argument("--open-after", action="store_true")
    ap.add_argument("--plain", action="store_true")
    ap.add_argument("--ui-style", action="store_true", default=True)
    ap.add_argument("--no-ui-style", dest="ui_style", action="store_false")
    ap.add_argument("--wrap-md", action="store_true")
    ap.add_argument("--wrap-title", default="")
    ap.add_argument("--no-file", action="store_true")
    ap.add_argument("--no-filename-counts", action="store_true")
    ap.add_argument("--no-frontmatter", action="store_true")
    ap.add_argument("--no-map", action="store_true")
    ap.add_argument("--fence-turns", action="store_true")
    ap.add_argument("--stdout", action="store_true")
    ap.add_argument("--clipboard", action="store_true")
    ap.add_argument("--manifest", dest="manifest", action="store_true", default=True)
    ap.add_argument("--no-manifest", dest="manifest", action="store_false")
    ap.add_argument("--manifest-path", type=Path)

    # Safe archive pipeline: persisted defaults are overridden only for this invocation.
    pipeline = ap.add_argument_group('verified export archive')
    pipeline.add_argument('--archive', dest='archive_enabled', action='store_true', default=None)
    pipeline.add_argument('--no-archive', dest='archive_enabled', action='store_false')
    pipeline.add_argument('--source-copy', dest='copy_source', action='store_true', default=None)
    pipeline.add_argument('--no-source-copy', dest='copy_source', action='store_false')
    pipeline.add_argument('--archive-cleanup', dest='archive_cleanup', action='store_true', default=None)
    pipeline.add_argument('--no-archive-cleanup', dest='archive_cleanup', action='store_false')
    pipeline.add_argument('--archiver-path', help='Exact 7-Zip-compatible CLI executable; auto-discovered otherwise')
    pipeline.add_argument('--archive-backend', choices=['auto', 'python', '7zip'],
                          help='auto uses 7-Zip for LZMA; Python supports explicit Deflate exports')
    pipeline.add_argument('--separate-archives', action='store_true', help='Keep one independently bounded archive set per session instead of bundling a batch')
    pipeline.add_argument('--archive-max-bytes', type=int, help='Hard ceiling for every ZIP, at most 512000000 bytes; larger exports become independent parts')
    pipeline.add_argument('--archive-level', type=int)
    pipeline.add_argument('--archive-method', choices=['LZMA', 'Deflate'])
    pipeline.add_argument('--archive-dictionary', help='LZMA dictionary size, e.g. 256m')
    pipeline.add_argument('--archive-word-size', type=int)
    pipeline.add_argument('--archive-threads', type=int)
    pipeline.add_argument('--show-archive-config', action='store_true')
    pipeline.add_argument('--set-archive-default', action='append', metavar='KEY=VALUE',
                          help='Persist a default (archive, copy_source, cleanup, archiver, backend, level, method, dictionary, word_size, threads, max_bytes, review, review_chunk_bytes)')
    review = ap.add_argument_group('optional text review')
    review.add_argument('--review', dest='review', action='store_true', default=None,
                        help='Include lossless text review parts inside the same archive (opt-in)')
    review.add_argument('--no-review', dest='review', action='store_false',
                        help='Only the Markdown, manifest and optional native JSONL (default)')
    review.add_argument('--review-chunk-bytes', type=int, default=None,
                        help='Maximum UTF-8 bytes per review part including header (4096..1500000)')
    review.add_argument('--review-from', type=Path, metavar='EXPORT_ZIP_OR_TEXT',
                        help='Explicitly create a standalone review ZIP and text folder from an existing export')
    access = ap.add_mutually_exclusive_group()
    access.add_argument('--diagnose-archive', action='append', type=Path, metavar='ZIP_PATH',
                        help='Read-only current-runtime ZIP/LZMA diagnostics; repeatable; JSON output')
    access.add_argument('--diagnose-access', action='append', type=Path, metavar='PATH',
                        help='Inspect read access and Windows ACLs for an explicit path; repeatable')
    access.add_argument('--repair-access', action='append', type=Path, metavar='EXPORT_PATH',
                        help='Restore inherited Windows permissions on explicit generated exports; repeatable')
    ap.add_argument('--archive-check', choices=['full', 'metadata'], default='full',
                    help='For --diagnose-archive: full hash/CRC decoding (default) or metadata only')
    ap.add_argument('--archive-max-dictionary-mib', type=int, default=512,
                    help='For --diagnose-archive: explicit per-member LZMA dictionary guard (default: 512 MiB)')
    ap.add_argument("--tokenizer", choices=["auto", "tiktoken", "regex"], default="auto")
    ap.add_argument("--token-encoding", default=DEFAULT_TOKEN_ENCODING)
    ap.add_argument("--require-tiktoken", action="store_true")
    ap.add_argument("--tokenizer-info", action="store_true")
    ap.add_argument("--source-truncation", choices=["annotate", "preserve", "error"], default="annotate")
    ap.add_argument("--redact", action="store_true")
    ap.add_argument("--fix-mojibake", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--keep-mojibake", action="store_true")
    ap.add_argument("--keep-hogs", action="store_true")
    ap.add_argument("--max-line-chars", type=int, default=20_000)
    ap.add_argument("--max-repeated-lines", type=int, default=25)
    ap.add_argument("--tool-outputs", choices=["none", "summary", "tail", "full"], default="full")
    ap.add_argument("--max-tool-chars", type=int, default=20_000)
    ap.add_argument("--json", dest="json_result", action="store_true")
    display = ap.add_argument_group('listing and Markdown presentation')
    display.add_argument('--sort', metavar='FIELDS', default=None)
    display.add_argument('--sort-order', choices=['auto', 'asc', 'desc'], default=None)
    display.add_argument('--no-pager', action='store_const', const='never', dest='pager',
                         help='Disable pagination in listings and interactive browsing. Keep every matching row selectable.')
    display.add_argument('--pager', choices=['auto', 'always', 'never'], default=None)
    display.add_argument('--page-size', type=int, default=None, metavar='ROWS')
    display.add_argument('--timestamps', action='store_true', default=None)
    display.add_argument('--no-timestamps', dest='timestamps', action='store_false')
    display.add_argument('--timestamp-timezone', default=None, metavar='ZONE')
    config_group.add_argument('--set-default', action='append', metavar='KEY=VALUE')
    pipeline.add_argument('--work-dir', type=Path, metavar='DIRECTORY', default=None)
    from dataclasses import asdict
    from codex_exporter.archive_pipeline import ArchiveSettings, package_export
    from codex_exporter.preferences import DEFAULTS as DISPLAY_DEFAULTS, validate_preferences, update_preferences
    from codex_exporter.cli_help import configure_help
    configuration_error = None
    try:
        cfg = load_config()
    except (RuntimeError, OSError) as exc:
        cfg, configuration_error = {}, exc
    saved_display = cfg.get('display_defaults') or {}
    preferences = {**DISPLAY_DEFAULTS, **(saved_display if isinstance(saved_display, dict) else {})}
    help_archive_fields = {key: value for key, value in (cfg.get('archive_defaults') or {}).items()
                          if key in ArchiveSettings.__dataclass_fields__} if isinstance(cfg.get('archive_defaults') or {}, dict) else {}
    help_archive = ArchiveSettings(**help_archive_fields)
    archive_arg_fields = (('archive_enabled', 'archive'), ('copy_source', 'copy_source'),
        ('archive_cleanup', 'cleanup'), ('archiver_path', 'archiver'), ('archive_backend', 'backend'),
        ('archive_level', 'level'), ('archive_method', 'method'), ('archive_dictionary', 'dictionary'),
        ('archive_word_size', 'word_size'), ('archive_threads', 'threads'), ('archive_max_bytes', 'max_bytes'),
        ('review', 'review'), ('review_chunk_bytes', 'review_chunk_bytes'), ('work_dir', 'work_dir'))
    try:
        help_output_directory = str(configured_out_dir(cfg))
    except (TypeError, ValueError, OSError):
        help_output_directory = str(FALLBACK_OUT_DIR) + ' (saved output path is invalid; inspect --show-config)'
    configure_help(ap, version=__version__, defaults={**preferences, 'fast': None, 'progress': True,
        'mode': 'last-response (thread with cloud sources, --browse or --since)',
        **{argument: getattr(help_archive, field) for argument, field in archive_arg_fields},
        'out_dir': help_output_directory,
        'filename_template': cfg.get('filename_template') or DEFAULT_FILENAME_TEMPLATE})
    if len(sys.argv) == 1:
        ap.print_help()
        return 0
    args = ap.parse_args()
    try:
        session_commands.prepare(args, ap)
        cloud_sources.prepare(args, ap)
    except ValueError as exc:
        ap.error(str(exc))
    if args.inspect_thread:
        try:
            report = cloud_sources.inspect_local(args.inspect_thread, codex_home())
        except (ValueError, OSError) as exc:
            ap.error(str(exc))
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.reset_config:
        config_path().unlink(missing_ok=True)
        print(config_path())
        return 0
    if configuration_error is not None:
        ap.error(f'{configuration_error}. Use --reset-config to restore defaults or repair that file.')
    if args.show_config:
        print(json.dumps({"config_path": str(config_path()), **cfg}, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    if args.stdout and args.json_result:
        ap.error('--stdout emits Markdown and cannot share stdout with --json; choose one output representation')
    if args.manifest_path:
        args.manifest_path = args.manifest_path.expanduser().resolve()
    if args.set_default:
        try:
            updated = update_preferences(cfg, args.set_default)
        except ValueError as exc:
            ap.error(str(exc))
        save_config(cfg)
        print(json.dumps(updated, indent=2, sort_keys=True))
        return 0
    for key in DISPLAY_DEFAULTS:
        if getattr(args, key) is None:
            setattr(args, key, preferences[key])
    config_only = any((args.set_archive_default, args.show_archive_config, args.print_out_dir,
        args.set_default_out_dir, args.choose_default_out_dir, args.set_filename_template,
        args.print_filename_template, args.reset_filename_template, args.diagnose_archive,
        args.diagnose_access, args.repair_access))
    from codex_exporter.display import DisplaySettings, sort_rows, print_listing, validate_sort
    try:
        if not config_only:
            if not isinstance(saved_display, dict) or set(saved_display) - set(DISPLAY_DEFAULTS):
                raise ValueError('Saved display_defaults contains unknown keys or is not an object; inspect --show-config')
            validate_preferences({key: getattr(args, key) for key in DISPLAY_DEFAULTS})
        display_settings = DisplaySettings() if config_only else DisplaySettings(args.sort, args.sort_order, args.pager, args.page_size)
        listing_kind = ('turns' if args.list_turns else 'messages' if args.list else
                        'responses' if args.list_responses else 'sessions' if
                        (args.list_sessions or args.audit_sessions or args.browse or args.chatgpt_audit) else 'events' if args.report_events else None)
        if listing_kind:
            validate_sort(args.sort, kind=listing_kind)
        from codex_exporter.timestamps import TimestampFormatter
        timestamp_formatter = TimestampFormatter() if config_only else TimestampFormatter(args.timestamps, args.timestamp_timezone)
    except ValueError as exc:
        ap.error(str(exc))
    if args.diagnose_archive:
        if any((args.session_ids, args.session_id, args.jsonl, args.project, args.sessions_file,
                args.latest_session, args.browse, args.chatgpt_export, args.review_from,
                args.set_archive_default, args.reset_config, args.set_default_out_dir,
                args.set_filename_template, args.reset_filename_template, args.choose_default_out_dir)):
            ap.error('Archive diagnostics cannot be combined with export sources or configuration changes')
        if args.archive_max_dictionary_mib < 1:
            ap.error('--archive-max-dictionary-mib must be positive')
        from codex_exporter.archive_diagnostics import diagnose_archive
        reports = [diagnose_archive(path, full=args.archive_check == 'full',
                                    max_dictionary_mib=args.archive_max_dictionary_mib)
                   for path in args.diagnose_archive]
        print(json.dumps(reports[0] if len(reports) == 1 else reports, ensure_ascii=False, indent=2))
        return 0 if all(report['ok'] for report in reports) else 1
    if args.diagnose_access or args.repair_access:
        if any((args.session_ids, args.session_id, args.jsonl, args.project, args.sessions_file,
                args.latest_session, args.browse, args.chatgpt_export, args.review_from)):
            ap.error('Access inspection/repair cannot be combined with export source selectors')
        from codex_exporter.file_access import diagnose_access, repair_export_access
        if args.repair_access:
            try:
                inspected = repair_export_access(args.repair_access)
            except (OSError, ValueError) as exc:
                print(json.dumps({'operation': 'repair_access', 'repaired': False,
                                  'error': str(exc)}, ensure_ascii=False, indent=2))
                return 1
            ok = all(item.get('repaired') for item in inspected)
        else:
            inspected = [diagnose_access(path) for path in args.diagnose_access]
            ok = all(item.get('readable') for item in inspected)
        print(json.dumps(inspected[0] if len(inspected) == 1 else inspected, ensure_ascii=False, indent=2))
        return 0 if ok else 1
    review_disabled_explicitly = args.review is False
    if args.set_archive_default:
        defaults = dict(cfg.get('archive_defaults') or {})
        conversions = {'archive': ('archive', lambda x: x.lower() in ('true', 'yes', 'on', '1')),
                       'copy_source': ('copy_source', lambda x: x.lower() in ('true', 'yes', 'on', '1')),
                       'cleanup': ('cleanup', lambda x: x.lower() in ('true', 'yes', 'on', '1')),
                       'archiver': ('archiver', str), 'backend': ('backend', str), 'level': ('level', int),
                       'method': ('method', str), 'dictionary': ('dictionary', str),
                       'word_size': ('word_size', int), 'threads': ('threads', int),
                       'review': ('review', lambda x: x.lower() in ('true', 'yes', 'on', '1')),
                       'review_chunk_bytes': ('review_chunk_bytes', int), 'max_bytes': ('max_bytes', int),
                       'work_dir': ('work_dir', str)}
        for setting in args.set_archive_default:
            if '=' not in setting:
                ap.error('--set-archive-default must use KEY=VALUE')
            key, raw = setting.split('=', 1)
            if key not in conversions:
                ap.error(f'Unsupported archive default: {key}')
            if key in ('archive', 'copy_source', 'cleanup', 'review') and raw.lower() not in ('true','false','yes','no','on','off','1','0'):
                ap.error(f'Expected boolean value for {key}')
            field, convert = conversions[key]
            try:
                defaults[field] = convert(raw)
            except ValueError as exc:
                ap.error(f'Bad value for {key}: {exc}')
        try:
            ArchiveSettings(**defaults).validate()
        except (TypeError, ValueError) as exc:
            ap.error(str(exc))
        cfg['archive_defaults'] = defaults
        save_config(cfg)
        print(json.dumps(defaults, indent=2, sort_keys=True))
        return 0
    if args.show_archive_config:
        print(json.dumps(asdict(ArchiveSettings(**(cfg.get('archive_defaults') or {}))), indent=2, sort_keys=True))
        return 0

    if args.reset_config:
        config_path().unlink(missing_ok=True)
        print(config_path())
        return 0
    if args.set_filename_template is not None:
        cfg["filename_template"] = args.set_filename_template
        save_config(cfg)
        print(args.set_filename_template)
        return 0
    if args.reset_filename_template:
        cfg.pop("filename_template", None)
        save_config(cfg)
        print(DEFAULT_FILENAME_TEMPLATE)
        return 0
    if args.print_filename_template:
        print(str(cfg.get("filename_template") or DEFAULT_FILENAME_TEMPLATE))
        return 0
    if args.choose_default_out_dir:
        selected = choose_directory(configured_out_dir(cfg))
        if selected is None:
            return 1
        cfg["last_out_dir"] = str(selected.resolve())
        save_config(cfg)
        print(selected.resolve())
        return 0
    if args.set_default_out_dir:
        chosen = args.set_default_out_dir.expanduser().resolve()
        chosen.mkdir(parents=True, exist_ok=True)
        cfg["last_out_dir"] = str(chosen)
        save_config(cfg)
        print(chosen)
        return 0
    if args.show_config:
        print(json.dumps({"config_path": str(config_path()), **cfg}, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    if args.print_out_dir:
        print(configured_out_dir(cfg).resolve())
        return 0
    archive_options = dict(cfg.get('archive_defaults') or {})
    for argument, field in archive_arg_fields:
        value = getattr(args, argument)
        if value is not None:
            archive_options[field] = str(value) if field == 'work_dir' else value
    try:
        archive_settings = ArchiveSettings(**archive_options)
        archive_settings.validate()
    except (TypeError, ValueError) as exc:
        ap.error(f'Invalid archive configuration: {exc}')
    args.review = archive_settings.review
    args.review_chunk_bytes = archive_settings.review_chunk_bytes

    if args.catalog_select:
        from codex_exporter.browser import browse_sessions as choose
        try:
            def catalog_provider():
                return list_session_descriptors(projects=args.projects, exact_case=args.case_sensitive)
            if not session_commands.select(args, catalog_provider, display_settings, print_session_list, choose, ap):
                return 0
        except (OSError, ValueError, RuntimeError, OverflowError, RecursionError) as exc:
            ap.error(f'Session selection failed: {exc}')
    if args.audit_sessions:
        from codex_exporter.modern import audit
        report = audit(codex_home(), args.projects or '')
        report['threads'] = sort_rows(report['threads'], kind='sessions', sort=args.sort, order=args.sort_order)
        print_listing(json.dumps(report, ensure_ascii=False, indent=2, default=str).splitlines(),
                      settings=display_settings, title='Session audit', json_output=args.json_result)
        return 0
    since_values = [('turn', args.since_turn), ('id', args.since_id),
                    ('text', args.since_text), ('time', args.since_time)]
    since_selector = args.since
    for kind, value in since_values:
        if value is not None:
            since_selector = f'{kind}:{value}'
    args.since = since_selector
    if args.since is not None and not args.since.strip():
        ap.error('--since requires a nonempty selector; use --list-turns to inspect anchors')
    if args.since_occurrence is not None and (not args.since or args.since_occurrence < 1):
        ap.error('--since-occurrence requires --since and a positive match number')
    if args.last_n_turns is not None and args.last_n_turns < 1:
        ap.error('--last-n-turns/--last must be positive')
    if args.turn is not None:
        if args.turn < 1 or args.mode not in (None, 'thread', 'turn') or args.response is not None:
            ap.error('--turn needs a positive turn number and cannot override --mode or --response')
        args.mode, args.response = 'turn', args.turn
    if args.since:
        if args.mode not in (None, 'thread', 'chat-actions') or any((args.last_n_turns,
                args.response, args.message, args.from_message, args.to_message, args.live_context)):
            ap.error('--since exports chronological turns through the snapshot end; conflicting record selectors are unsupported')
        args.mode = args.mode or 'thread'
    if args.list_turns and any((args.since, args.last_n_turns, args.response, args.message,
                               args.from_message, args.to_message, args.live_context)):
        ap.error('--list-turns lists original user turns and cannot combine with record selectors')
    if args.live_context and archive_settings.copy_source and not args.no_file and (
            args.last_n_turns is not None or (args.mode or 'last-response') not in ('thread', 'chat-actions')):
        ap.error('Native excerpts cannot map reconstructed live context exactly; omit --live-context or use --no-source-copy')
    from codex_exporter.progress import ProgressReporter
    reporter = ProgressReporter(style=args.progress_style,
                                enabled=args.progress if args.progress is not None else True)
    with reporter, ExitStack() as job:
        from codex_exporter.review import review_existing_export, _validate_chunk_bytes
        try:
            _validate_chunk_bytes(args.review_chunk_bytes)
        except ValueError as exc:
            ap.error(str(exc))

        def preferred_output(result: dict[str, Any]) -> str | None:
            return result.get('archive') or result.get('review_archive') or result.get('file') or result.get('review_directory')

        def report_output(result: dict[str, Any]) -> None:
            if not args.json_result:
                if result.get('review_directory'):
                    print(f"Review text files: {result['review_directory']}", file=sys.stderr)
                paths = result.get('archives') or result.get('review_archives') or [preferred_output(result)]
                for path in paths:
                    if path:
                        print(path)

        bundle_batch = False
        private_outputs = False
        publish_destinations: dict[str, Path] = {}

        def finish_export(result: dict[str, Any], snapshot: Any) -> dict[str, Any]:
            if result.get('file') and not result.get('skipped'):
                from dataclasses import replace
                settings = replace(archive_settings, archive=False, review=False) if bundle_batch else archive_settings
                result = package_export(result, snapshot.path, settings, snapshot=snapshot,
                                        review=False if bundle_batch else args.review,
                                        review_chunk_bytes=args.review_chunk_bytes, reporter=reporter,
                                        destination=publish_destinations.get(str(result['file'])),
                                        private_output=private_outputs)
            return result

        if args.review_from:
            if review_disabled_explicitly:
                ap.error('--review-from cannot be combined with --no-review')
            if any((args.project, args.session_id, args.jsonl, args.sessions_file,
                    args.latest_session, args.browse, args.chatgpt_export)):
                ap.error('--review-from cannot be combined with another source selector')
            if any((args.redact, args.no_file, args.stdout, args.clipboard, args.list,
                    args.list_responses, args.message is not None, args.response is not None,
                    args.from_message is not None, args.to_message is not None,
                    args.last_n_turns is not None, args.since, args.list_turns, args.live_context, args.chatgpt_audit)):
                ap.error('--review-from preserves existing text; redaction, no-file, stdout/clipboard, and record selectors are unsupported')
            if args.mode is not None:
                ap.error('--review-from preserves the existing export mode; --mode is unsupported')
            if any((args.reasoning_summaries, args.plain, args.wrap_md, args.no_frontmatter,
                    args.no_map, args.fence_turns, args.keep_hogs, args.tool_outputs != 'full',
                    args.source_truncation != 'annotate', args.max_line_chars != 20_000,
                    args.max_repeated_lines != 25, args.max_tool_chars != 20_000,
                    not args.manifest, args.manifest_path is not None, args.save_as,
                    args.choose_out_dir, args.name, args.filename_template,
                    args.collision != 'rename')):
                ap.error('--review-from preserves existing rendered content and uses rename collisions; rendering and selection overrides are unsupported')
            source = args.review_from.expanduser().resolve()
            output = args.out_dir.expanduser().resolve() if args.out_dir else source.parent
            result = review_existing_export(source, output, chunk_bytes=args.review_chunk_bytes, progress=reporter,
                                            archive=archive_settings.archive, max_bytes=archive_settings.max_bytes)
            reporter.set_detail("Standalone review conversion")
            if args.json_result:
                print(json.dumps(result, ensure_ascii=False))
            else:
                report_output(result)
            if args.open_after:
                open_in_file_manager(Path(preferred_output(result)), select=bool(result.get('review_archive')))
            return 0

        if args.cloud_requested:
            if args.redact and archive_settings.copy_source and not (args.no_file or args.list_cloud):
                ap.error('--redact requires --no-source-copy for saved cloud exports.')
            try:
                cloud_sources.acquire(args, job, reporter, archive_settings.work_dir)
            except (OSError, ValueError, RuntimeError, OverflowError, RecursionError) as exc:
                ap.error(f'Cloud history could not be acquired: {exc}')
            if args.list_cloud:
                return 0
        args.mode = args.mode or 'last-response'

        if args.chatgpt_export:
            if any((args.project, args.session_id, args.jsonl, args.sessions_file, args.latest_session, args.browse,
                    args.since, args.list_turns, args.last_n_turns, args.response, args.message,
                    args.from_message, args.to_message)):
                ap.error('--chatgpt-export cannot be combined with Codex source or record selectors')
            from codex_exporter.chatgpt_archive import export_chatgpt, audit_chatgpt
            if args.chatgpt_audit:
                report = audit_chatgpt(args.chatgpt_export.expanduser().resolve(),
                    conversation_ids=args.chatgpt_id, title_match=args.chatgpt_title_regex,
                    project_id=args.chatgpt_project_id,
                    progress=args.progress if args.progress is not None else sys.stderr.isatty())
                report['matched'] = sort_rows(report['matched'], kind='sessions', sort=args.sort or 'native', order=args.sort_order)
                print_listing(json.dumps(report, ensure_ascii=False, indent=2).splitlines(),
                    settings=display_settings, title='ChatGPT account export audit', json_output=args.json_result)
                return 0
            out = args.out_dir.expanduser().resolve() if args.out_dir else configured_out_dir(cfg).expanduser().resolve()
            exported = export_chatgpt(args.chatgpt_export.expanduser().resolve(), out,
                conversation_ids=args.chatgpt_id, title_match=args.chatgpt_title_regex,
                project_id=args.chatgpt_project_id,
                progress=args.progress if args.progress is not None else sys.stderr.isatty(),
                show_timestamps=args.timestamps, timestamp_timezone=args.timestamp_timezone)
            if args.json_result:
                print(json.dumps(exported, ensure_ascii=False))
            else:
                for item in exported: print(item['file'])
            if not exported:
                print('WARNING: no conversation records matched the supplied filters.', file=sys.stderr)
            return 0

        if args.chatgpt_audit:
            ap.error('--chatgpt-audit requires --chatgpt-export ZIP_OR_DIRECTORY')
        with reporter.stage("Initialize tokenizer", unit="steps", detail=args.tokenizer):
            configure_token_counter(encoding=args.token_encoding, mode=args.tokenizer, require=args.require_tiktoken)
        if args.tokenizer_info:
            print(json.dumps({"python": sys.executable, **token_counter_info()}, ensure_ascii=False, indent=2, sort_keys=True))
            if not any((args.cloud_requested, args.session_id, args.jsonl, args.sessions_file, args.latest_session, args.browse)):
                return 0

        global _SOURCE_TRUNCATION_POLICY
        _SOURCE_TRUNCATION_POLICY = args.source_truncation
        if args.redact and archive_settings.copy_source and not args.no_file:
            ap.error('--redact does not redact the native JSONL; use --no-source-copy or --no-archive --no-source-copy')
        with reporter.stage("Resolve sources", unit="files") as meter:
            sources = resolve_source_paths(args, ap)
            meter.update(len(sources))
        bundle_batch = (len(sources) > 1 and archive_settings.archive and not args.separate_archives
                        and not any((args.no_file, args.list, args.list_responses, args.list_turns)))
        from codex_exporter.file_access import validate_export_paths
        protected_sources = [source for source, _ in sources] + args.cloud_inputs
        if args.manifest_path:
            validate_export_paths({'manifest': args.manifest_path}, protected_sources)

        def validate_destination(destination: Path) -> None:
            outputs = {'Markdown': destination}
            if args.manifest:
                outputs['manifest'] = args.manifest_path or destination.with_suffix('.manifest.json')
                if (archive_settings.archive and args.manifest_path
                        and args.manifest_path.parent.resolve() != destination.parent.resolve()):
                    ap.error('--manifest-path must be in the Markdown output directory for a flat archive; use --no-archive for a separate directory')
            if archive_settings.copy_source:
                outputs['native JSONL'] = destination.with_suffix('.jsonl')
            if archive_settings.archive:
                outputs['archive'] = destination.with_suffix('.zip')
            if args.unknown_events == 'sidecar':
                outputs['unknown-event sidecar'] = destination.with_suffix('.unknown.jsonl')
            validate_export_paths(outputs, protected_sources)

        if archive_settings.archive and not args.no_file and not args.list and not args.list_responses and not args.list_turns:
            if not args.manifest:
                ap.error('Default archive needs a manifest; pass --manifest or --no-archive')
            from codex_exporter.archive_pipeline import find_archiver
            if archive_settings.effective_backend() == '7zip':
                find_archiver(archive_settings.archiver)  # Fail before generating output if unavailable.
        if args.save_as and len(sources) != 1:
            ap.error("--save-as is only valid for a single source")
        if args.manifest_path and len(sources) != 1:
            ap.error("--manifest-path is only valid for a single source")

        out_dir = args.out_dir.expanduser().resolve() if args.out_dir else configured_out_dir(cfg).expanduser().resolve()
        if args.choose_out_dir:
            selected = choose_directory(out_dir)
            if selected is None:
                return 1
            out_dir = selected.resolve()
        if (args.out_dir or args.choose_out_dir) and args.remember_out_dir:
            cfg["last_out_dir"] = str(out_dir)
            save_config(cfg)
        template = (
            DEFAULT_STABLE_FILENAME_TEMPLATE if args.stable_filenames
            else args.filename_template or str(cfg.get("filename_template") or DEFAULT_FILENAME_TEMPLATE)
        )
        if bundle_batch:
            from string import Formatter
            aggregate_fields = {field for _, field, _, _ in Formatter().parse(template) if field}
            if aggregate_fields & {'lines', 'tokens'}:
                ap.error('An aggregate archive has per-session metrics; its filename template cannot use {lines} or {tokens}. Use {title}, {mode}, {stamp}, or --separate-archives.')
        if args.save_filename_template:
            cfg["filename_template"] = template
            save_config(cfg)

        if args.fast:
            if args.mode != 'thread' or args.list or args.list_responses or args.list_turns or args.live_context:
                ap.error('--fast supports chronological --mode thread, including --since/--last, without list or live-context modes')
            if args.clipboard or args.stdout or args.no_file or args.wrap_md or args.save_as or not args.manifest or args.no_frontmatter or args.fence_turns or args.no_map or args.manifest_path is not None:
                ap.error('--fast requires a normal file export with manifest (no clipboard/stdout/save-as/wrap)')

        private_outputs = (archive_settings.archive and archive_settings.cleanup
                           and not any((args.no_file, args.list, args.list_responses, args.list_turns)))
        job_directory = None
        if private_outputs:
            from codex_exporter.storage import work_directory_parent, require_space
            require_space(out_dir, 0, stage='final archive publication headroom')
            work_parent = work_directory_parent(out_dir, archive_settings.work_dir)
            job_directory = Path(job.enter_context(tempfile.TemporaryDirectory(prefix='.codex-job-', dir=work_parent)))

        from codex_exporter.storage import error_context
        error_work = job_directory or (Path(archive_settings.work_dir).expanduser() if archive_settings.work_dir else
            Path(tempfile.gettempdir()) if any((args.no_file, args.list, args.list_responses, args.list_turns)) else out_dir)
        job.enter_context(error_context(stage='snapshot or rendering', work_dir=error_work, output_dir=out_dir))

        def archive_candidate(public_path: Path) -> Path | None:
            from codex_exporter.archive_pipeline import avoid_existing_archive
            try:
                return avoid_existing_archive(public_path, args.collision)
            except FileExistsError:
                if args.collision != 'skip':
                    raise
                return None

        reserved_output_paths: set[str] = set()

        def claim_output(public_path: Path) -> Path | None:
            original = public_path
            counter = 1
            while True:
                candidate = archive_candidate(public_path) if archive_settings.archive else public_path
                if candidate is None:
                    return None
                candidate = resolve_collision(candidate, args.collision)
                if candidate is None:
                    return None
                key = str(candidate.resolve()).casefold()
                if key not in reserved_output_paths:
                    reserved_output_paths.add(key)
                    return candidate
                if args.collision == 'skip':
                    return None
                if args.collision != 'rename':
                    raise FileExistsError('Two selected sources resolve to the same output name; use --collision rename or a unique filename template: ' + str(candidate))
                counter += 1
                public_path = original.with_name(f'{original.stem}-{counter}{original.suffix}')

        def skip_export(public_path: Path, session_id: str) -> None:
            results.append({'file': None, 'skipped': True, 'requested_output': str(public_path),
                            'session_id': session_id, 'skip_reason': 'An output already exists'})
            if not args.json_result:
                print(f'Skipped existing output: {public_path}', file=sys.stderr)

        def rendered_path(public_path: Path) -> Path:
            if not private_outputs:
                return public_path
            assert job_directory is not None
            # One private subdirectory per source prevents collision with explicit
            # manifest names and batch members while retaining the public basename.
            folder = job_directory / f'export-{len(publish_destinations) + 1:04d}'
            folder.mkdir()
            staged = folder / public_path.name
            publish_destinations[str(staged)] = public_path.with_suffix('.zip')
            return staged

        def warn_source_gaps(gaps):
            if gaps:
                print(f'WARNING: {len(gaps):,} NUL-only source gap(s) detected. Their origin and any missing content are unknown. '
                      'Turn numbers count observed complete user records. Original gap bytes are retained if selected; '
                      'the source-gap audit also records gaps outside the selected excerpt.', file=sys.stderr)

        def record_turn_listing(index, source_path, session_id):
            rows = sort_rows(turn_rows(index), kind='turns', sort=args.sort, order=args.sort_order)
            excluded = len(index.injected_context_lines)
            turn_listings.append({'source': str(source_label), 'session_id': session_id,
                **({'cloud_source': cloud_info} if cloud_info else {}),
                'turn_index_policy': 'human_user_turns_v2', 'source_prefix_sha256': index.sha256,
                'source_prefix_bytes': index.size_bytes,
                'source_physical_bytes_at_open': index.physical_size_bytes,
                'deferred_tail_bytes': index.deferred_tail_bytes,
                'context_records_excluded_from_anchors': excluded,
                'source_gap_policy': SOURCE_GAP_POLICY,
                'source_gaps': [{**gap.audit(index.sha256), 'included_in_source_prefix': True} for gap in index.source_gaps],
                'turns': rows})
            warn_source_gaps(index.source_gaps)
            if excluded:
                print(f'NOTE: {excluded:,} complete injected/service context records remain in the source but are not user-turn anchors. '
                      'Inspect this listing before reusing numeric selectors from older versions; native IDs and source lines stay stable.', file=sys.stderr)
            if not args.json_result:
                lines = [f'User turns: {source_label}']
                for row in rows:
                    stamp = ''.join(c for c in (row['timestamp'] or '-') if c.isprintable())
                    turn_id = ''.join(c for c in (row['turn_id'] or '-') if c.isprintable())
                    lines.append(f"{row['turn']:>5}  {stamp}  {turn_id}  {row['preview']}")
                print_listing(lines, settings=display_settings, title=f'User turns: {source_label}')

        results: list[dict[str, Any]] = []
        clipboard_parts: list[str] = []
        fast_catalog = None
        base_args = args
        turn_listings: list[dict[str, Any]] = []
        record_listings: list[dict[str, Any]] = []
        for source_path, supplied_sid in sources:
            args = copy.copy(base_args)
            cloud_info = args.cloud_paths.get(source_path)
            if cloud_info:
                # A local catalog title or an unselected prompt may belong to a different scope.
                if (args.mode != 'thread' or args.since or args.last_n_turns or args.redact
                        or args.list or args.list_responses or args.list_turns):
                    cloud_info = {k: v for k, v in cloud_info.items() if k != 'title'}
                if args.redact:
                    cloud_info = {k: v for k, v in cloud_info.items() if k not in ('source_url', 'share_id')}
                args.name = args.name or cloud_info.get('title') or f'Cloud thread {supplied_sid[-8:]}'
            source_label = (Path(f'normalized-cloud-{supplied_sid[-8:]}.jsonl') if cloud_info else source_path)
            from codex_exporter.snapshot import snapshot_source
            from codex_exporter.selection import index_turns, index_live_turns, resolve_since, excerpt_turns, excerpt_records, turn_rows, SOURCE_GAP_POLICY
            if args.list_turns and source_path.suffix.casefold() != '.zst':
                try:
                    if not cloud_info:
                        cloud_info = cloud_sources.imported_header(source_path)
                        if cloud_info:
                            supplied_sid = cloud_info['thread_id']
                    turn_index = index_live_turns(source_path, progress=reporter)
                except ValueError as exc:
                    ap.error(str(exc))
                record_turn_listing(turn_index, source_path, supplied_sid)
                continue
            if job_directory is not None:
                staging_dir = job_directory
            elif archive_settings.work_dir:
                from codex_exporter.storage import work_directory_parent
                staging_dir = work_directory_parent(out_dir, archive_settings.work_dir)
            else:
                staging_dir = out_dir if not (args.no_file or args.list or args.list_responses or args.list_turns) else None
            with snapshot_source(source_path, directory=staging_dir, reporter=reporter) as snapshot:
                if not cloud_info:
                    try:
                        cloud_info = cloud_sources.imported_header(snapshot.path)
                    except ValueError as exc:
                        ap.error(str(exc))
                    if cloud_info:
                        supplied_sid = cloud_info['thread_id']
                        args.name = args.name or f'Cloud thread {supplied_sid[-8:]}'
                        source_label = Path(f'normalized-cloud-{supplied_sid[-8:]}.jsonl')
                if cloud_info:
                    snapshot.metadata['original_source'] = str(source_label)
                    snapshot.metadata['cloud_source'] = cloud_info
                    snapshot.metadata['source_representation'] = 'normalized_cloud_jsonl'
                preselected = False
                single_turn_selection = False
                turn_index = None
                needs_turns = args.list_turns or (args.list_responses and not args.live_context) or args.since or (not args.live_context and not (args.list or args.list_responses)
                    and (args.last_n_turns is not None or args.mode in ('turn', 'response', 'last-response')))
                if needs_turns:
                    try:
                        with reporter.stage('Index user turns', total=snapshot.size_bytes) as meter:
                            turn_index = index_turns(snapshot, progress=meter)
                    except ValueError as exc:
                        ap.error(str(exc))
                    if args.list_turns:
                        record_turn_listing(turn_index, source_path, supplied_sid)
                        continue
                    warn_source_gaps(turn_index.source_gaps)
                    if turn_index.injected_context_lines:
                        print(f'NOTE: Turn indexing excluded {len(turn_index.injected_context_lines):,} complete context envelopes from human turn anchors; '
                              'their native bytes remain in the selected interval. Numeric selectors may differ from older versions.', file=sys.stderr)
                    start_turn, stop_turn = None, None
                    descriptor = mode_descriptor(args)
                    try:
                        if args.since:
                            anchor = resolve_since(turn_index, args.since, occurrence=args.since_occurrence)
                            start_turn = anchor.number
                            descriptor = f'{args.mode}-since-turn-{start_turn:04d}'
                        elif args.list_responses:
                            pass
                        elif args.last_n_turns is not None:
                            if not turn_index.turns:
                                raise ValueError('No actual user turns were found for --last')
                            start_turn = max(1, len(turn_index.turns) - args.last_n_turns + 1)
                            if args.mode in ('turn', 'response'):
                                scoped_count = len(turn_index.turns) - start_turn + 1
                                if args.response is None or not 1 <= args.response <= scoped_count:
                                    raise ValueError(f'--response must be 1..{scoped_count:,} within the --last user-turn scope')
                                start_turn = stop_turn = start_turn + args.response - 1
                                args.response = 1
                                single_turn_selection = True
                            elif args.mode == 'last-response':
                                start_turn = len(turn_index.turns)
                                single_turn_selection = True
                            args.last_n_turns = None
                        elif args.mode in ('turn', 'response'):
                            if args.response is None:
                                raise ValueError(f'--mode {args.mode} requires --response N')
                            anchor = resolve_since(turn_index, f'turn:{args.response}')
                            start_turn = stop_turn = anchor.number
                            args.response = 1
                            single_turn_selection = True
                        elif args.mode == 'last-response' and turn_index.turns:
                            start_turn = len(turn_index.turns)
                            single_turn_selection = True
                        if start_turn is not None:
                            with reporter.stage('Select native JSONL interval') as meter:
                                snapshot = excerpt_turns(snapshot, start_turn, stop_turn, index=turn_index, progress=meter)
                            preselected = True
                            if args.since:
                                snapshot.metadata['selection']['requested_selector'] = args.since
                                snapshot.metadata['selection']['requested_occurrence'] = args.since_occurrence
                                if args.since.startswith('time:'):
                                    from codex_exporter.selection import parse_since_time
                                    snapshot.metadata['selection']['resolved_time_threshold'] = parse_since_time(args.since[5:]).isoformat()
                            args._selection_descriptor = descriptor
                    except ValueError as exc:
                        ap.error(str(exc))
                auto_stream_eligible = (args.mode == 'thread' and not any((args.list, args.list_responses,
                    args.clipboard, args.stdout, args.no_file, args.wrap_md, args.save_as, not args.manifest,
                    args.last_n_turns is not None, args.live_context, args.no_frontmatter, args.fence_turns, args.no_map, args.manifest_path is not None)))
                use_fast = args.fast if args.fast is not None else (
                    auto_stream_eligible and snapshot.size_bytes >= args.fast_threshold_mib * 1048576
                )
                if use_fast:
                    from codex_exporter.modern import discover, stream_export
                    if fast_catalog is None and not cloud_info:
                        fast_catalog = {r['session_id']: r for r in discover(codex_home())}
                    row = (fast_catalog or {}).get(supplied_sid)
                    sid = supplied_sid or parse_session_id_from_name(source_path)
                    index_title = read_session_index_title(sid) if not args.name else ''
                    title = normalize_title(args.name or index_title or (row or {}).get('title') or sid or source_path.stem)
                    title_source = ('cloud_source' if cloud_info and not base_args.name else
                                    'user_override' if args.name else 'session_index' if index_title else
                                    (row or {}).get('title_source') or 'catalog_fallback')
                    fast_out = out_dir
                    # Apply the same persisted naming preference as the classic renderer.
                    # Stream mode cannot honestly compute exact full-output token counts
                    # before writing; leave {counts} blank and record this in the manifest.
                    from string import Formatter
                    stream_template = template
                    accepted = {'title': safe_slug(title, max_len=70), 'session_id': sid,
                        'session_short': sid[-8:], 'session_short_part': '_' + sid[-8:],
                        'mode': mode_descriptor(args), 'stamp': export_stamp(), 'counts': ''}
                    invalid = {field for _, field, _, _ in Formatter().parse(stream_template)
                        if field not in accepted and field is not None}
                    if invalid:
                        ap.error('Streaming filename template cannot use precomputed output metrics: '
                                 + ', '.join(sorted(invalid)))
                    if '/' in stream_template or '\\' in stream_template:
                        ap.error('--filename-template must specify a basename, not a directory')
                    filename = safe_export_filename(stream_template.format(**accepted))
                    # A short UUID is essential to avoid collisions between identically titled threads.
                    if sid[-8:].lower() not in filename.lower():
                        filename = safe_export_filename(Path(filename).stem + '_' + sid[-8:] + '.md')
                    from codex_exporter.archive_pipeline import avoid_existing_archive
                    stream_path = claim_output(fast_out / filename)
                    if stream_path is None:
                        skip_export(fast_out / filename, sid)
                        continue
                    validate_destination(stream_path)
                    stream_path = rendered_path(stream_path)
                    result = stream_export(snapshot.path, stream_path, session_id=sid, title=title,
                        title_source=title_source, snapshot=snapshot, mode=mode_descriptor(args),
                        include_reasoning_summaries=args.reasoning_summaries,
                        tool_outputs=args.tool_outputs, max_tool_chars=args.max_tool_chars,
                        strip=False,  # preserve every recorded printable character in stream mode
                        max_line_chars=args.max_line_chars, max_repeated_lines=args.max_repeated_lines,
                        source_truncation=args.source_truncation, unknown_events=args.unknown_events,
                        collision=args.collision, redact=args.redact, strict_events=args.strict_events,
                        reporter=reporter, protected_sources=protected_sources,
                        show_timestamps=args.timestamps, timestamp_timezone=args.timestamp_timezone)
                    validate_destination(Path(result["file"]))
                    result = finish_export(result, snapshot)
                    results.append(result)
                    if args.report_events:
                        print(json.dumps({'stream_event_count': result.get('rendered_records'),
                             'unknown_event_count': result.get('unknown_event_count'),
                             'parse_error_count': result.get('parse_error_count')}), file=sys.stderr)
                    if args.open_after and not bundle_batch and preferred_output(result):
                        open_in_file_manager(Path(preferred_output(result)), select=True)
                    if not bundle_batch:
                        report_output(result)
                    continue
                reset_runtime_audit()
                include_actions = args.mode in {"thread", "response", "turn", "last-response", "chat-actions", "actions"} or args.list_responses
                with reporter.stage("Parse captured records", total=snapshot.metadata.get("captured_line_count"), unit="records") as meter:
                    records, meta = parse_session(
                        path=snapshot.path,
                        include_actions=include_actions,
                        include_reasoning_summaries=args.reasoning_summaries,
                        reconstruct_live_context=args.live_context,
                        tool_outputs=args.tool_outputs,
                        max_tool_chars=args.max_tool_chars,
                        strip=not args.keep_hogs,
                        max_line_chars=args.max_line_chars,
                        max_repeated_lines=args.max_repeated_lines,
                        progress=meter,
                    )
                if args.report_events:
                    event_settings = display_settings if not any((args.list, args.list_responses, args.list_turns)) else DisplaySettings(pager=args.pager, page_size=args.page_size)
                    report_event_audit(meta, settings=DisplaySettings(sort=event_settings.sort,
                        sort_order=event_settings.sort_order, pager='never' if args.json_result else event_settings.pager,
                        page_size=event_settings.page_size))
                if args.strict_events and sum(counter_to_dict(meta.get("_unknown_event_types")).values()):
                    raise RuntimeError("Unknown event schemas were detected; inspect --report-events or the manifest.")
                if args.list:
                    rows = print_message_list(records, settings=display_settings, json_output=args.json_result)
                    record_listings.append({'source': str(source_label), 'messages': rows,
                        **({'cloud_source': cloud_info} if cloud_info else {})})
                    continue
                if args.list_responses:
                    if preselected:
                        turn_index = index_turns(snapshot, progress=reporter)
                    rows = print_response_list(records, settings=display_settings, json_output=args.json_result, turn_index=turn_index)
                    record_listings.append({'source': str(source_label), 'responses': rows,
                        'turn_index_policy': 'human_user_turns_v2' if turn_index is not None else 'reconstructed_display_records',
                        'source_gap_policy': SOURCE_GAP_POLICY,
                        'source_gaps': snapshot.metadata.get('selection', {}).get('source_gaps',
                            [gap.audit(turn_index.sha256) for gap in turn_index.source_gaps] if turn_index is not None else []),
                        'source_snapshot': snapshot.metadata})
                    continue

                try:
                    scoped = select_last_n_turns(records, args.last_n_turns)
                    if preselected and single_turn_selection and args.mode == 'turn':
                        selected_records = records
                    elif preselected and single_turn_selection and args.mode in ('response', 'last-response'):
                        selected_records = [record for record in records if not (record.kind == 'message' and record.role == 'user')]
                    else:
                        selected_records = choose_records(scoped, args)
                    if not selected_records and args.mode not in ('thread', 'chat-actions'):
                        raise ValueError(f'No records matching --mode {args.mode} are present in the captured selection. '
                                         'Choose an earlier turn or retry after additional records are written.')
                except (ValueError, RuntimeError) as exc:
                    ap.error(str(exc))
                # A subset archive carries only the native lines behind its rendered records.
                # Contiguous turn exports already retain their complete source interval.
                if archive_settings.copy_source and not args.no_file and (
                        args.mode not in ('thread', 'turn', 'chat-actions') or
                        (args.last_n_turns is not None and not preselected) or
                        (args.mode == 'turn' and base_args.last_n_turns is not None and not single_turn_selection)):
                    try:
                        with reporter.stage('Select matching native records') as meter:
                            snapshot = excerpt_records(snapshot, selected_records, progress=meter)
                    except ValueError as exc:
                        ap.error(str(exc))
                    if turn_index is None:
                        warn_source_gaps(snapshot.metadata['selection'].get('source_gaps'))
                effective_sid = supplied_sid or parse_session_id_from_name(source_path) or str(meta.get("id") or "")
                title = discover_title(records, meta, args.name, effective_sid)
                descriptor = mode_descriptor(args)
                with reporter.stage("Render selected records", unit="characters", detail=f"{len(selected_records):,} selected records") as meter:
                    if args.mode == "thread" and not args.plain:
                        text = render_thread_export(records=selected_records, title=title, source=source_label, mode=descriptor, meta=meta, session_id=effective_sid, include_frontmatter=not args.no_frontmatter, include_map=not args.no_map, fence_turns=args.fence_turns, source_sha=snapshot.sha256, source_snapshot=snapshot.metadata, show_timestamps=args.timestamps, timestamp_timezone=args.timestamp_timezone, progress=meter)
                    elif args.mode == "turn" and not args.plain and not args.ui_style:
                        text = render_thread_export(records=selected_records, title=title, source=source_label, mode=descriptor, meta=meta, session_id=effective_sid, include_frontmatter=not args.no_frontmatter, include_map=not args.no_map, fence_turns=args.fence_turns, source_sha=snapshot.sha256, source_snapshot=snapshot.metadata, show_timestamps=args.timestamps, timestamp_timezone=args.timestamp_timezone, progress=meter)
                    else:
                        text = render_export(selected_records, title, source_label, descriptor, args.plain, args.ui_style, not args.plain, source_sha=snapshot.sha256, show_timestamps=args.timestamps, timestamp_timezone=args.timestamp_timezone, progress=meter)
                        if cloud_info and not args.plain:
                            text = cloud_sources.note(snapshot.metadata) + text
                with reporter.stage("Normalize rendered text", unit="steps",
                                    total=int(not args.keep_mojibake) + 2 + int(args.wrap_md)) as meter:
                    if not args.keep_mojibake:
                        meter.update(detail="Repair configured text encoding artifacts")
                        text = cp437_cp1252_mojibake_repair(text)
                        meter.advance(1)
                    meter.update(detail="Apply configured redaction")
                    text = redact(text, args.redact)
                    meter.advance(1)
                    meter.update(detail="Apply configured text cleanup")
                    text = strip_hogs(text, enabled=not args.keep_hogs, max_line_chars=args.max_line_chars, max_repeated_lines=args.max_repeated_lines)
                    meter.advance(1)
                    if args.wrap_md:
                        meter.update(detail="Wrap Markdown")
                        text = wrap_markdown(text, title=args.wrap_title or None)
                        meter.advance(1)
                with reporter.stage("Count rendered output", unit="characters", detail=token_field_label()) as meter:
                    text = finalize_count_placeholders(text, progress=meter)

                include_short = args.stable_filenames or args.include_session_short_id or len(sources) > 1
                filename = render_filename(template, title=title, mode=descriptor, session_id=effective_sid, text=text, include_session_short_id=include_short)
                if args.no_filename_counts:
                    filename = render_filename(template.replace("{counts}", ""), title=title, mode=descriptor, session_id=effective_sid, text=text, include_session_short_id=include_short)
                output_path: Path | None = None
                if not args.no_file:
                    out_dir.mkdir(parents=True, exist_ok=True)
                    candidate = out_dir / filename
                    if args.save_as:
                        selected_path = choose_save_file(out_dir, filename)
                        if selected_path is None:
                            return 1
                        candidate = selected_path
                        if args.remember_out_dir:
                            cfg["last_out_dir"] = str(candidate.parent.resolve())
                            save_config(cfg)
                    output_path = claim_output(candidate)
                    if output_path is None:
                        skip_export(candidate, effective_sid)
                        continue
                    if output_path is not None:
                        validate_destination(output_path)
                        output_path = rendered_path(output_path)
                        output_path.parent.mkdir(parents=True, exist_ok=True)
                        with reporter.stage("Write Markdown", unit="characters", total=len(text)) as meter:
                            write_rendered_text(output_path, text, progress=meter)

                manifest_path = None
                if args.manifest:
                    with reporter.stage("Write manifest", unit="files", total=1) as meter:
                        manifest = build_manifest(source=source_label, output=output_path, session_id=effective_sid, title=title, mode=descriptor, records=selected_records, meta=meta, text=text, redacted=args.redact, source_sha=snapshot.sha256, source_snapshot=snapshot.metadata)
                        manifest['timestamp_policy'] = timestamp_formatter.metadata()
                        if output_path and private_outputs:
                            manifest['output']['path'] = str(publish_destinations[str(output_path)].with_suffix('.md'))
                        explicit_manifest = (output_path.parent / args.manifest_path.name
                            if private_outputs and output_path and args.manifest_path else args.manifest_path)
                        manifest_path = write_manifest(manifest, output_path, explicit_manifest)
                        meter.update(1)
                if args.stdout:
                    if len(sources) > 1:
                        print(f"\n<!-- codex-export source: {source_label} -->\n")
                    print(text, end="")
                if args.clipboard:
                    clipboard_parts.append(text)
                result = {
                    "version": __version__, "file": str(output_path) if output_path else None,
                    "manifest": str(manifest_path) if manifest_path else None,
                    "source_jsonl": str(source_label), "source_sha256": snapshot.sha256,
                    "source_snapshot": snapshot.metadata, "decoded_source_bytes": snapshot.size_bytes,
                    "session_id": effective_sid or None, "title": title, "mode": descriptor,
                    "lines": count_lines(text), "token_count": approx_token_count(text), "token_counter": token_counter_info(),
                    "parse_error_count": len(meta.get("_parse_errors", [])), "repaired_json_line_count": len(meta.get("_repaired_json_lines", [])),
                    "redacted": bool(args.redact), "models": collect_models(selected_records, meta),
                }
                if output_path is not None:
                    result = finish_export(result, snapshot)
                results.append(result)
                if args.open_after and not bundle_batch and preferred_output(result):
                    open_in_file_manager(Path(preferred_output(result)), select=True)
                if output_path and not bundle_batch:
                    report_output(result)

        args = base_args
        if bundle_batch and results:
            from codex_exporter.batch_archive import package_batch
            from codex_exporter.archive_pipeline import avoid_existing_archive
            batch_template = template.replace('{counts}', '')
            batch_name = render_filename(batch_template, title=getattr(args, 'batch_title', None) or 'selected_sessions', mode='batch',
                session_id='', text='', include_session_short_id=False)
            candidate = archive_candidate(out_dir / batch_name)
            if candidate is None:
                skipped_sources = results
                results = [{'skipped': True, 'skip_reason': 'An aggregate archive already exists',
                            'requested_output': str((out_dir / batch_name).with_suffix('.zip')),
                            'exports': skipped_sources}]
                if not args.json_result:
                    print(f'Skipped existing batch archive: {out_dir / batch_name}', file=sys.stderr)
            else:
                bundled = package_batch(results, candidate.with_suffix('.zip'), archive_settings, reporter=reporter)
                results = [bundled]
                report_output(bundled)
                if args.open_after and preferred_output(bundled):
                    open_in_file_manager(Path(preferred_output(bundled)), select=True)
        if args.list or args.list_responses:
            reporter.set_detail(f'{len(record_listings):,} source listing(s)')
            if args.json_result:
                print(json.dumps(record_listings[0] if len(record_listings) == 1 else record_listings, ensure_ascii=False))
            return 0
        if args.list_turns:
            reporter.set_detail(f"{sum(len(item['turns']) for item in turn_listings):,} user turns")
            if args.json_result:
                print(json.dumps(turn_listings[0] if len(turn_listings) == 1 else turn_listings, ensure_ascii=False))
            return 0
        reporter.set_detail(f"{len(results):,} export(s)")
        if args.clipboard and clipboard_parts:
            copy_to_clipboard("\n\n".join(clipboard_parts))
        if args.json_result:
            print(json.dumps(results[0] if len(results) == 1 else results, ensure_ascii=False))
        return 0


def main() -> int:
    try:
        return _main()
    except OSError as exc:
        import errno
        if exc.errno not in (errno.ENOSPC, getattr(errno, 'EDQUOT', -1)):
            raise
        print(f'ERROR: {exc}\nThe current job stopped and its owned temporary files were cleaned. '
              'Choose a work drive with more free space using --work-dir DIRECTORY, '
              'and verify free space on the output drive. Original Codex sources were not deleted.', file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
