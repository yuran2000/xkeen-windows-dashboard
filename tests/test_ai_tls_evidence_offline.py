# -*- coding: utf-8 -*-
"""The route evidence uses TLS only and accepts a bounded report for one provider."""

import json
from pathlib import Path
import socket
import ssl
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ai_tls_probe as tls
from ai_error_codes import error_codes, validated_error_codes
import dashboard as d


class Connection:
    family = socket.AF_INET6

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def version(self):
        return "TLSv1.3"


connection = Connection()
calls = []


def wrap(sock, *, server_hostname):
    assert sock is connection
    calls.append(server_hostname)
    return connection


context = SimpleNamespace(wrap_socket=wrap)
with patch.object(tls.ssl, "create_default_context", return_value=context), \
        patch.object(tls.socket, "create_connection", return_value=connection) as dial:
    result = tls.probe_host("chatgpt.com")
    assert result["tls"] == "TLSv1.3" and result["family"] == "IPv6"
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2
    dial.assert_called_once_with(("chatgpt.com", 443), timeout=5)
    assert calls == ["chatgpt.com"]
with patch.object(tls.socket, "create_connection", side_effect=socket.gaierror):
    assert tls.probe_host("chatgpt.com")["result"] == "dns"

assert error_codes('403 Forbidden: {"code":"unsupported_country_region_territory"}') == [
    "HTTP 403", "unsupported_country_region_territory"]
assert error_codes('status_code":403 LOCATION_NOT_ELIGIBLE') == ["HTTP 403", "LOCATION_NOT_ELIGIBLE"]
assert validated_error_codes(["raw log text", "HTTP 403", "verification_required", "HTTP 403"]) == [
    "HTTP 403", "verification_required"]

measured_at = int(time.time())
report = {"version":1, "provider":"openai", "device":"Ноутбук", "measured_at":measured_at,
          "targets":[result, {"host":"api.openai.com", "result":"certificate", "token":"ignore me"}]}
clean = tls.validate_report(report, "openai")
assert clean["device"] == "Ноутбук" and "token" not in clean["targets"][1]

d.app.config.update(TESTING=True)
client = d.app.test_client()
url = "/api/xkeen/ai-tls-report/openai"
with tempfile.TemporaryDirectory() as path, patch.object(d, "_app_base_dir", return_value=path):
    assert client.get(url).status_code == 302
    assert client.get("/api/xkeen/ai-tls-probe.py").status_code == 302
    with client.session_transaction() as state:
        state["logged_in"] = True
    assert client.get(url).get_json()["report"] is None
    download = client.get("/api/xkeen/ai-tls-probe.py")
    assert download.status_code == 200 and b"wrap_socket" in download.data
    download.close()

    assert client.post(url, json=report, headers={"Origin":"https://example.invalid"}).status_code == 403
    assert client.post(url, data=b"x" * 17000, content_type="application/json").status_code == 413
    assert client.post(url, json={**report, "provider":"claude"}).status_code == 400
    assert client.post(url, json={**report, "measured_at":measured_at + 800}).status_code == 400
    assert client.post(url, json={**report, "targets":[result, {"host":"example.com","result":"ok"}]}).status_code == 400
    assert client.post(url, json=report).get_json()["report"] == clean
    assert client.get(url).get_json()["report"] == clean
    assert client.post(url, json={**report, "measured_at":measured_at - 200}).status_code == 409
    assert client.get("/api/xkeen/ai-tls-report/claude").get_json()["report"] is None
    assert client.get("/api/xkeen/ai-tls-report/unknown").status_code == 404
    assert client.get(url).get_json()["report"] == clean
    cache = Path(path) / "backups" / "ai-tls-reports.json"
    assert json.loads(cache.read_text(encoding="utf-8")) == {"openai":clean}

print("test_ai_tls_evidence_offline: OK")
