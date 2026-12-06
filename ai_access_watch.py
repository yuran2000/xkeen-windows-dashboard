"""Watch local Claude Code and Codex error records and alert about explicit region refusals."""

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from ai_error_codes import error_codes
from antigravity_watch import anchor, configure, deliver, drain, lock, queue, read, task_command, task_xml, write


TASK_NAME = "XKeenAIAccessWatch"
WATCH_DIR = "AIAccessWatch"
PANEL_SIGNALS = ("region", "forbidden", "auth", "limit", "network", "server")
QUIET_SECONDS = 600
FRESH_SECONDS = 180
MAX_LINE = 1024 * 1024
MAX_PER_FILE = 2 * MAX_LINE
MAX_TAIL = 8 * MAX_LINE
MAX_FILES = 96
MAX_AGE = 3 * 86400
TEXT_TYPES = ("message", "code", "type", "status", "status_code", "http_status_code", "error", "cause")
REGION = {
    "openai": re.compile(
        r"\bunsupported_country_region_territory\b|\bcountry, region, or territory not supported\b|"
        r"\bopenai.?s services are not available in (?:your|this) (?:country|region)\b", re.I),
    "claude": re.compile(
        r"\b(?:unsupported_region|unsupported_country|country_not_supported|region_not_supported)\b|"
        r"\b(?:claude(?: code)?|anthropic.?s (?:api|services)|the api) (?:is|are) not available "
        r"(?:in|from) (?:your|this) (?:country|region)\b|"
        r"\b(?:your|this) (?:country|region) is not supported\b", re.I),
}
HTTP_STATUS = re.compile(
    r"\b(?:HTTP(?:/\d+(?:\.\d+)?)?|unexpected status|status(?:_code)?|API Error)"
    r"[\s:=]+([45]\d\d)\b|^([45]\d\d)\b", re.I)
PROVIDERS = {
    "claude": ("Claude Code", "https://www.anthropic.com/legal/supported-regions"),
    "openai": ("Codex", "https://help.openai.com/en/articles/7947663-chatgpt-and-openai-api-supported-countries-and-territories"),
}
MOSCOW = timezone(timedelta(hours=3))


def _error_fields(value, depth=0):
    if isinstance(value, str):
        return [value[:4096]]
    if depth >= 3 or not isinstance(value, dict):
        return []
    parts = []
    for key in TEXT_TYPES:
        item = value.get(key)
        if key in ("status", "status_code", "http_status_code") and type(item) is int:
            parts.append(f"status {item}")
        elif key in ("error", "cause") or isinstance(item, str):
            parts.extend(_error_fields(item, depth + 1))
    return parts


def _classify(provider, parts):
    text = " ".join(parts)
    if REGION[provider].search(text):
        return "region"
    codes = {int(first or second) for first, second in HTTP_STATUS.findall(text)}
    lowered = text.casefold()
    if 429 in codes or re.search(r"\b(?:rate_limit_error|ratelimitexceeded|usagelimitexceeded|quota_exceeded)\b", lowered):
        return "limit"
    if 401 in codes or re.search(r"\b(?:authentication_error|unauthorized|verification_required)\b", lowered):
        return "auth"
    if 403 in codes or re.search(r"\b(?:permission_error|request_forbidden)\b", lowered):
        return "forbidden"
    if any(code >= 500 for code in codes) or "internalservererror" in lowered:
        return "server"
    if re.search(r"\b(?:econnreset|etimedout|enotfound|eai_again|tls handshake|dns lookup|no response from api|timed out|stream disconnected)\b", lowered):
        return "network"
    return None


def _classify_record(provider, row):
    """Recognize only error envelopes written by the client itself."""
    if not isinstance(row, dict):
        return None
    if provider == "openai":
        payload = row.get("payload")
        if row.get("type") != "event_msg" or not isinstance(payload, dict) or payload.get("type") != "error":
            return None
        info = payload.get("codex_error_info", payload.get("codexErrorInfo"))
        parts = _error_fields(payload)
        if isinstance(info, dict):
            for name in ("httpConnectionFailed", "responseStreamConnectionFailed",
                         "responseStreamDisconnected", "responseTooManyFailedAttempts",
                         "http_connection_failed", "response_stream_connection_failed"):
                if name in info:
                    parts.extend(_error_fields(info[name]))
        elif isinstance(info, str):
            parts.append(info[:128])
    elif provider == "claude":
        if row.get("type") == "assistant" and row.get("isApiErrorMessage") is True:
            message = row.get("message") or {}
            content = message.get("content", []) if isinstance(message, dict) else []
            parts = _error_fields(row.get("error")) + _error_fields(row.get("apiError"))
            if isinstance(content, list):
                parts.extend(block["text"][:4096] for block in content[:8]
                             if isinstance(block, dict) and block.get("type") == "text"
                             and isinstance(block.get("text"), str))
        elif row.get("type") == "system" and row.get("subtype") == "api_error":
            parts = _error_fields(row)
        else:
            return None
    else:
        return None
    kind = _classify(provider, parts)
    return (kind, error_codes(' '.join(parts))) if kind else None


def classify_record(provider, row):
    event = _classify_record(provider, row)
    return event[0] if event else None


def _event_time(row):
    stamp = row.get("timestamp")
    if not isinstance(stamp, str):
        return 0
    try:
        date = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        return date.timestamp() if date.tzinfo else 0
    except (ValueError, OverflowError):
        return 0


def _discover(root, provider, now):
    if provider == "claude":
        paths = (root / "projects").glob("*/*.jsonl")
    else:
        today = datetime.fromtimestamp(now).date()
        paths = (path for day in range(4)
                 for path in (root / "sessions" / (today - timedelta(days=day)).strftime("%Y/%m/%d")).glob("rollout-*.jsonl"))
    newest = []
    for path in paths:
        try:
            status = path.stat()
        except OSError:
            continue
        if status.st_mtime >= now - MAX_AGE:
            newest.append((path, status.st_mtime))
    return (path for path, _ in sorted(newest, key=lambda item: item[1], reverse=True)[:MAX_FILES])


def _marked_line(provider, line):
    if provider == "claude":
        return b'"isApiErrorMessage"' in line or b'"api_error"' in line
    return b'"event_msg"' in line and b'"error"' in line


def _scan_file(path, provider, state, initialize, since, now):
    with path.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        identity = [stat.st_dev, stat.st_ino]
        offset = 0
        discarding = False
        events = []
        if initialize:
            offset = stat.st_size
            if offset:
                stream.seek(offset - 1)
                discarding = stream.read(1) != b"\n"
        else:
            previous = state.get("offset", 0)
            if (state.get("identity") == identity and 0 <= previous <= stat.st_size
                    and anchor(stream, previous) == state.get("anchor")):
                offset = previous
                discarding = bool(state.get("discarding"))
            elif stat.st_size > MAX_TAIL:
                offset = stat.st_size - MAX_TAIL
                discarding = True
            stream.seek(offset)
            start = offset
            while offset - start < MAX_PER_FILE:
                line = stream.readline(MAX_LINE + 1)
                if not line:
                    break
                complete = line.endswith(b"\n")
                if not complete and len(line) <= MAX_LINE and not discarding:
                    break
                offset += len(line)
                if discarding or not complete:
                    discarding = not complete
                    continue
                if len(line) > MAX_LINE or not _marked_line(provider, line):
                    continue
                try:
                    row = json.loads(line)
                    event = _classify_record(provider, row)
                    when = _event_time(row) if event else 0
                except (ValueError, UnicodeError, RecursionError):
                    continue
                if event and max(since, now - MAX_AGE) <= when <= now + 60:
                    kind, codes = event
                    events.append((kind, min(when, now), codes))
        return {"identity": identity, "offset": offset, "anchor": anchor(stream, offset),
                "discarding": discarding}, events


def _message(provider, when):
    name, policy = PROVIDERS[provider]
    stamp = datetime.fromtimestamp(when, MOSCOW).strftime("%d.%m.%Y %H:%M МСК")
    return (f"XKeen · {name}\nЯвный отказ по региону в локальном журнале.\n"
            f"Проверь доступность своей страны по официальному списку и действующее правило сервиса в XKeen.\n"
            f"{policy}\n{stamp}")


def check(roots, state_dir, *, initialize=False, now=None, sender=deliver):
    now = time.time() if now is None else now
    cursor = state_dir / "cursor.json"
    with lock(state_dir / "scan.lock"):
        state = read(cursor)
        if state and "since" not in state:
            raise RuntimeError("The saved AI-access cursor is invalid")
        if initialize and state:
            return {"baseline_exists": True}
        first = not state
        since = state.get("since", now)
        old_files = state.get("files", {})
        newest_files = {}
        last_seen = state.get("last_seen", {})
        last_notice = state.get("last_notice", {})
        last_errors = state.get("last_errors", {})
        status = {}
        for provider, root in roots.items():
            provider_seen = last_seen.setdefault(provider, {})
            sources = errors = 0
            new_region = 0
            for path in _discover(root, provider, now):
                key = hashlib.sha256(f"{provider}:{path}".encode("utf-8")).hexdigest()
                try:
                    pos, events = _scan_file(path, provider, old_files.get(key, {}), first, since, now)
                except OSError:
                    errors += 1
                    if key in old_files:
                        newest_files[key] = old_files[key]
                    continue
                newest_files[key] = pos
                sources += 1
                for kind, when, codes in events:
                    if when >= last_errors.get(provider, {}).get("at", 0):
                        last_errors[provider] = {"at": when, "codes": codes}
                    if when <= provider_seen.get(kind, 0):
                        continue
                    provider_seen[kind] = when
                    if kind == "region":
                        new_region = max(new_region, when)
            if new_region and now - last_notice.get(provider, 0) >= QUIET_SECONDS:
                queue(state_dir, (provider, new_region, "region"), _message(provider, new_region))
                last_notice[provider] = now
            status[provider] = {"sources": sources, "errors": errors, "observed": provider_seen,
                                "last_error": last_errors.get(provider)}
        write(cursor, {"since": since, "files": newest_files, "last_seen": last_seen,
                       "last_notice": last_notice, "last_errors": last_errors})
        result = {"checked_at": now, "providers": status}
        if not initialize:
            result.update(drain(state_dir, sender))
        write(state_dir / "last-run.json", result)
        return result


def install(roots, state_dir, *, task_name=TASK_NAME):
    configured = read(state_dir / "telegram.json")
    if not configured.get("token_dpapi") or not configured.get("chat_id"):
        raise RuntimeError("Configure Telegram before registering the task")
    if task_command("/Query", "/TN", task_name, "/XML").returncode == 0:
        raise RuntimeError("The scheduled task already exists")
    who = subprocess.run(["whoami.exe", "/user", "/nh", "/fo", "csv"],
                         check=True, capture_output=True, timeout=10)
    sid = re.search(rb"S-1-(?:[0-9]+-)*[0-9]+", who.stdout)
    if not sid:
        raise RuntimeError("Windows user SID unavailable")
    interpreter = Path(sys.executable).with_name("pythonw.exe")
    if not interpreter.is_file():
        raise RuntimeError("pythonw.exe is missing")
    watcher = Path(__file__).resolve()
    args = ["-B", "-X", "utf8", str(watcher), "--state-dir", str(state_dir),
            "--claude-root", str(roots["claude"]), "--codex-root", str(roots["openai"])]
    check(roots, state_dir, initialize=True)
    with tempfile.TemporaryDirectory(prefix="task-", dir=state_dir) as folder:
        definition = Path(folder) / "task.xml"
        definition.write_text(task_xml(sid.group().decode("ascii"), interpreter, watcher, args,
                                       description="XKeen Claude and Codex regional alerts"),
                              encoding="utf-16")
        if task_command("/Create", "/TN", task_name, "/XML", str(definition)).returncode != 0:
            raise RuntimeError("Unable to register the scheduled task")
    if task_command("/Query", "/TN", task_name, "/XML").returncode != 0:
        raise RuntimeError("Unable to verify the scheduled task")
    if task_command("/Run", "/TN", task_name).returncode != 0:
        raise RuntimeError("Unable to start the scheduled task")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--configure", action="store_true")
    operation.add_argument("--install", action="store_true")
    operation.add_argument("--initialize", action="store_true")
    parser.add_argument("--state-dir", type=Path, default=Path(os.environ["LOCALAPPDATA"]) / WATCH_DIR)
    parser.add_argument("--claude-root", type=Path, default=Path(os.getenv("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"))
    parser.add_argument("--codex-root", type=Path, default=Path(os.getenv("CODEX_HOME") or Path.home() / ".codex"))
    args = parser.parse_args()
    roots = {"claude": args.claude_root.resolve(), "openai": args.codex_root.resolve()}
    state_dir = args.state_dir.resolve()
    try:
        if args.configure:
            configure(state_dir)
        elif args.install:
            install(roots, state_dir)
        else:
            result = check(roots, state_dir, initialize=args.initialize)
            print(json.dumps(result, ensure_ascii=False))
            return 2 if result.get("failed") else 0
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"AI access monitor: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
