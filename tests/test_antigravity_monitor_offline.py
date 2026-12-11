"""Verify the monitor API with a service and a watcher using different profiles."""
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import antigravity_watch as watch
import dashboard as panel


with tempfile.TemporaryDirectory() as tmp:
    base = Path(tmp)
    owner = base / "User One" / "AntigravityWatch"
    local = base / "Service"
    owner.mkdir(parents=True)
    report = {"checked_at": 200, "private_fixture": "TEST_DO_NOT_COPY"}
    (owner / "last-run.json").write_text(json.dumps(report), encoding="utf-8")
    (owner / "cursor.json").write_text('{"last_observed":{"RU":199,"untrusted":200}}', encoding="utf-8")
    task = base / "System32" / "Tasks" / watch.TASK_NAME
    task.parent.mkdir(parents=True)
    watcher = base / "Program Files" / "antigravity_watch.py"
    args = ["-B", "-X", "utf8", str(watcher), "--log", str(base / "logs"), "--state-dir", str(owner)]
    task.write_text(watch.task_xml("S-1-5-21-1", base / "pythonw.exe", watcher, args), encoding="utf-16")
    client = panel.app.test_client()
    endpoint = "/api/xkeen/antigravity-monitor"
    assert client.get(endpoint).status_code == 302
    with client.session_transaction() as session:
        session["logged_in"] = True
    with patch.dict(os.environ, {"LOCALAPPDATA": str(local), "SystemRoot": str(base)}), patch.object(
            panel.cfg, "ANTIGRAVITY_WATCH_STATE_DIR", "", create=True):
        if os.name == "nt":
            payload = client.get(endpoint).get_json()
            assert payload["checked_at"] == 200 and payload["signals"] == ["RU"]
            assert "TEST_DO_NOT_COPY" not in str(payload)
        with patch.object(panel.cfg, "ANTIGRAVITY_WATCH_STATE_DIR", str(base / "missing")):
            assert client.get(endpoint).get_json() == {"available": False}
        task.write_bytes(b"broken XML")
        assert client.get(endpoint).get_json() == {"available": False}
        with patch.dict(os.environ, {"LOCALAPPDATA": str(owner.parent)}):
            assert client.get(endpoint).get_json()["available"]
        with patch.object(panel.cfg, "ANTIGRAVITY_WATCH_STATE_DIR", str(owner)):
            assert client.get(endpoint).get_json()["checked_at"] == 200

print("test_antigravity_monitor_offline: OK")
