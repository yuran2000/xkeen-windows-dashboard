"""Passive, per-user Antigravity monitor for XKeen on Windows."""

import argparse
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from datetime import datetime, timedelta
import getpass
import hashlib
import json
import msvcrt
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from xml.sax.saxutils import escape

from ai_error_codes import error_codes

TASK_NAME = "XKeenAntigravityWatch"
TOKEN_PATTERN = re.compile(r"[0-9]+:[A-Za-z0-9_-]+")
UTF8 = "utf-8"


class DataBlob(ctypes.Structure):
    _fields_ = (("size", wintypes.DWORD), ("data", ctypes.c_void_p))


def _dpapi(data, decrypt=False):
    """Protect Telegram configuration for the current Windows user."""
    api = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    source_buffer = ctypes.create_string_buffer(data)
    source = DataBlob(len(data), ctypes.cast(source_buffer, ctypes.c_void_p))
    result = DataBlob()
    crypt = api.CryptUnprotectData if decrypt else api.CryptProtectData
    crypt.argtypes = (ctypes.POINTER(DataBlob), ctypes.c_void_p, ctypes.c_void_p,
                      ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                      ctypes.POINTER(DataBlob))
    crypt.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel.LocalFree.restype = ctypes.c_void_p
    if not crypt(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel.LocalFree(result.data)


def read(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError("Invalid state format")
    return value


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Queue filenames already contain a hash. Keep the staging path short on Windows.
    stage = path.with_name(f".{uuid.uuid4().hex}.tmp")
    try:
        stage.write_text(json.dumps(data, ensure_ascii=False), encoding=UTF8)
        os.replace(stage, path)
    finally:
        stage.unlink(missing_ok=True)


@contextmanager
def lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if stream.tell() == 0:
            stream.write(b"\0")
            stream.flush()
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def telegram(token, method, values):
    if not TOKEN_PATTERN.fullmatch(token):
        raise ValueError("Invalid bot token")
    req = urllib.request.Request(
        "https://api.telegram.org/bot" + token + "/" + method,
        data=json.dumps(values).encode(UTF8),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as result:
            data = json.load(result)
        if data.get("ok") is not True:
            raise RuntimeError("Telegram rejected the request")
        return data["result"]
    except Exception:
        # HTTP exceptions may contain a URL with the token.
        raise RuntimeError("Telegram API request failed") from None


def configure(root, token=None, chat_id=None, *, api=telegram):
    path = root / "telegram.json"
    if (root / "cursor.json").exists() and not path.exists():
        raise RuntimeError("A different Antigravity monitor already owns this state folder")
    if token is None:
        token = getpass.getpass("Telegram bot token: ").strip()
    if chat_id is None:
        chat_id = int(input("Private Telegram chat ID: ").strip())
    if type(chat_id) is not int or chat_id <= 0:
        raise ValueError("Expected a private Telegram chat ID")
    bot = api(token, "getMe", {})
    recipient = api(token, "getChat", {"chat_id": chat_id})
    if bot.get("is_bot") is not True or recipient.get("type") != "private" or recipient.get("id") != chat_id:
        raise RuntimeError("Private Telegram destination could not be verified")
    write(path, {"chat_id": chat_id, "token_dpapi": _dpapi(token.encode(UTF8)).hex()})


def deliver(root, text, *, api=telegram):
    config = read(root / "telegram.json")
    token = _dpapi(bytes.fromhex(config["token_dpapi"]), decrypt=True).decode(UTF8)
    api(token, "sendMessage", {"chat_id": config["chat_id"], "text": text,
                               "disable_web_page_preview": True})

REGION_RU = re.compile(
    r"""\b(?:detected[_ ]location|location|region|country(?:[_ ]code)?)["']?\s*[:=]\s*["']?RU\b""",
    re.IGNORECASE,
)
HTTP_403 = re.compile(
    r"""\b(?:HTTP(?:/\d+(?:\.\d+)?)?\s*[:=]?\s*403|"""
    r"""(?:code|status(?:[_ ]code)?)["']?\s*[:=]?\s*["']?403|403\s+Forbidden)\b""",
    re.IGNORECASE,
)
QUIET_SECONDS = 600
ANCHOR_SIZE = 256


def anchor(stream, offset):
    start = max(0, offset - ANCHOR_SIZE)
    stream.seek(start)
    return hashlib.sha256(stream.read(offset - start)).hexdigest()


def scan(log, state, initialize=False):
    """Return the cursor after complete lines and each matching signal's first line."""
    cursor = state.get("cursor", {})
    events = {}
    recent_codes = []
    try:
        stream = log.open("rb")
    except FileNotFoundError:
        return cursor, events
    with stream:
        stat = os.fstat(stream.fileno())
        identity = [stat.st_dev, stat.st_ino]
        offset = 0
        if initialize:
            offset = stat.st_size
        elif cursor.get("identity") == identity:
            previous = cursor["offset"]
            if previous <= stat.st_size and anchor(stream, previous) == cursor["anchor"]:
                offset = previous
        stream.seek(offset)
        while not initialize:
            start = offset
            line = stream.readline()
            if not line.endswith(b"\n"):
                break
            offset += len(line)
            text = line.decode("utf-8", errors="replace")
            for name, pattern in (("RU", REGION_RU), ("HTTP 403", HTTP_403)):
                if pattern.search(text):
                    if name not in events:
                        events[name] = (start, hashlib.sha256(line).hexdigest())
                    recent_codes = error_codes(text) or recent_codes
        return {
            "identity": identity,
            "offset": offset,
            "anchor": anchor(stream, offset),
            "recent_codes": recent_codes,
        }, events



def queue(root, incident, text):
    key = hashlib.sha256(json.dumps(incident).encode(UTF8)).hexdigest()
    path = root / "queue" / (key + ".json")
    if not path.exists():
        write(path, {"text": text, "status": "pending"})


def drain(root, sender):
    result = {"sent": 0, "failed": 0}
    for path in sorted((root / "queue").glob("*.json")):
        job = read(path)
        if job.get("status") != "pending":
            continue
        # A lost response must not trigger repeat deliveries.
        job["status"] = "sending"
        write(path, job)
        try:
            sender(root, job["text"])
            job["status"] = "sent"
        except (RuntimeError, ValueError, OSError, KeyError):
            job["status"] = "failed"
        write(path, job)
        result[job["status"]] += 1
    return result


def check(log, root, *, initialize=False, now=None, sender=deliver):
    now = time.time() if now is None else now
    state_path = root / "cursor.json"
    with lock(root / "scan.lock"):
        state = read(state_path)
        if state_path.exists() and "cursor" not in state:
            raise RuntimeError("The saved log cursor is invalid")
        if initialize and state:
            return {"baseline_exists": True}
        cursor, events = scan(log, state, initialize=initialize or not state)
        observed = state.get("last_observed", {})
        alerts = [name for name in events if now - observed.get(name, 0) >= QUIET_SECONDS]
        if alerts:
            first = min(events[name] for name in alerts)
            incident = (cursor["identity"], *first)
            when = datetime.fromtimestamp(now).astimezone().strftime("%d.%m.%Y %H:%M %Z")
            signals = ", ".join(sorted(alerts))
            queue(root, incident, f"XKeen · Antigravity\nНовая ошибка {signals} в журнале.\n{when}")
        observed.update({name: now for name in events})
        previous_issue = state.get("last_error")
        codes = cursor.pop("recent_codes", [])
        issue = {"at": now, "codes": codes or (["HTTP 403"] if "HTTP 403" in events else [])} if events else previous_issue
        write(state_path, {"cursor": cursor, "last_observed": observed, "last_error": issue})
        result = {"checked_at": now, "signals": sorted(events), "last_error": issue}
        if not initialize:
            result.update(drain(root, sender))
        write(root / "last-run.json", result)
        return result


def task_xml(user_sid, interpreter, watch, task_args, *, description="Antigravity log alerts"):
    start_time = (datetime.now() + timedelta(seconds=30)).isoformat(timespec="seconds")
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
 <RegistrationInfo><Description>{escape(description)}</Description></RegistrationInfo>
 <Triggers>
  <CalendarTrigger><Repetition><Interval>PT1M</Interval><Duration>P1D</Duration><StopAtDurationEnd>false</StopAtDurationEnd></Repetition><StartBoundary>{start_time}</StartBoundary><Enabled>true</Enabled><ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger>
  <LogonTrigger><Enabled>true</Enabled><UserId>{escape(user_sid)}</UserId></LogonTrigger>
 </Triggers>
 <Principals><Principal id="Author"><UserId>{escape(user_sid)}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
 <Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy><DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries><StopIfGoingOnBatteries>false</StopIfGoingOnBatteries><StartWhenAvailable>true</StartWhenAvailable><RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable><Enabled>true</Enabled><Hidden>true</Hidden><ExecutionTimeLimit>PT1M</ExecutionTimeLimit></Settings>
 <Actions Context="Author"><Exec><Command>{escape(str(interpreter))}</Command><Arguments>{escape(subprocess.list2cmdline(task_args))}</Arguments><WorkingDirectory>{escape(str(watch.parent))}</WorkingDirectory></Exec></Actions>
</Task>
"""


def task_command(*args):
    return subprocess.run(["schtasks.exe", *args], capture_output=True, timeout=20)


def install(log, root, *, task_name=TASK_NAME):
    cfg = read(root / "telegram.json")
    if not cfg.get("token_dpapi") or not cfg.get("chat_id"):
        raise RuntimeError("Configure Telegram before registering the task")
    query = task_command("/Query", "/TN", task_name, "/XML")
    if query.returncode == 0:
        raise RuntimeError("The scheduled task already exists")
    who = subprocess.run(["whoami.exe", "/user", "/nh", "/fo", "csv"],
                         check=True, capture_output=True, timeout=10)
    sid = re.search(rb"S-1-(?:[0-9]+-)*[0-9]+", who.stdout).group().decode("ascii")
    interpreter = Path(sys.executable).with_name("pythonw.exe")
    if not interpreter.is_file():
        raise RuntimeError("pythonw.exe is missing")
    watcher = Path(__file__).resolve()
    task_args = ["-B", "-X", "utf8", str(watcher), "--log", str(log), "--state-dir", str(root)]
    check(log, root, initialize=True)
    with tempfile.TemporaryDirectory(prefix="task-", dir=root) as folder:
        task_file = Path(folder) / "task.xml"
        task_file.write_text(task_xml(sid, interpreter, watcher, task_args), encoding="utf-16")
        if task_command("/Create", "/TN", task_name, "/XML", str(task_file)).returncode != 0:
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
    parser.add_argument("--log", type=Path,
                        default=Path(os.environ["APPDATA"]) / "Antigravity" / "logs" / "language_server.log")
    parser.add_argument("--state-dir", type=Path,
                        default=Path(os.environ["LOCALAPPDATA"]) / "AntigravityWatch")
    args = parser.parse_args()
    log, root = args.log.resolve(), args.state_dir.resolve()
    try:
        if args.configure:
            configure(root)
            print("Telegram destination verified. No message sent.")
        elif args.install:
            install(log, root)
            print("XKeenAntigravityWatch registered. Interval: one minute.")
        else:
            result = check(log, root, initialize=args.initialize)
            print(json.dumps(result, ensure_ascii=False))
            return 2 if result.get("failed") else 0
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"Antigravity monitor: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
