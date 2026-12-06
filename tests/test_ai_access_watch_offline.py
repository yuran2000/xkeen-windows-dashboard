# -*- coding: utf-8 -*-
"""Verify trusted error envelopes, no historical replay, and regional alerts."""

from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import time
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ai_access_watch as w
import dashboard as d


def stamp(when):
    return datetime.fromtimestamp(when, timezone.utc).isoformat()


def claude(when, text, *, error=True):
    return {"type": "assistant", "timestamp": stamp(when), "isApiErrorMessage": error,
            "message": {"content": [{"type": "text", "text": text}]}}


def codex(when, text, *, event=True):
    return {"type": "event_msg" if event else "response_item", "timestamp": stamp(when),
            "payload": {"type": "error", "message": text}}


def append(path, *rows):
    with path.open("ab") as stream:
        for row in rows:
            stream.write(json.dumps(row).encode("utf-8") + b"\n")


def observed(result, provider):
    return result["providers"][provider]["observed"]


now = time.time()
openai_region = 'unexpected status 403 Forbidden: {"code":"unsupported_country_region_territory"}'
claude_region = 'API Error: 403 Your country is not supported. TEST_DO_NOT_COPY'
claude_edge = "API Error: Request blocked before it reached Anthropic's API (HTTP 403) · usually an unsupported region, or a VPN"
assert w.classify_record("claude", claude(now, claude_edge)) == "forbidden"
assert w.classify_record("claude", claude(now, claude_region)) == "region"
assert w.classify_record("openai", codex(now, openai_region)) == "region"
assert w.classify_record("openai", codex(now, "HTTP 403 verification_required")) == "auth"
assert w.classify_record("openai", codex(now, "HTTP 403 Forbidden")) == "forbidden"
assert w.classify_record("openai", codex(now, "HTTP 429")) == "limit"
assert w.classify_record("claude", claude(now, "API Error: HTTP 503")) == "server"
assert w.classify_record("claude", claude(now, "API Error: TLS handshake failed")) == "network"
assert w.classify_record("claude", claude(now, claude_region, error=False)) is None
assert w.classify_record("openai", codex(now, openai_region, event=False)) is None
assert w.classify_record("claude", {"type":"system","subtype":"api_error","error":
       {"status":403,"error":{"message":"Claude is not available in your country"}}}) == "region"
assert w.classify_record("openai", {"type":"event_msg","payload":{"type":"error","message":"request failed",
       "codex_error_info":{"httpConnectionFailed":{"http_status_code":403}}}}) == "forbidden"

with tempfile.TemporaryDirectory() as path:
    root = Path(path)
    claude_root = root / "claude"
    codex_root = root / "codex"
    cr = claude_root / "projects" / "test" / "session.jsonl"
    cd = codex_root / "sessions" / datetime.fromtimestamp(now).strftime("%Y/%m/%d") / "rollout-fixture.jsonl"
    for item in (cr, cd):
        item.parent.mkdir(parents=True)
    state = root / "state"
    names = {"claude": claude_root, "openai": codex_root}
    messages = []
    sender = lambda folder, text: messages.append(text)
    append(cr, claude(now - 120, claude_region))
    append(cd, codex(now - 120, openai_region))
    baseline = w.check(names, state, initialize=True, now=now, sender=sender)
    assert baseline["providers"]["claude"]["sources"] == 1
    assert baseline["providers"]["openai"]["sources"] == 1
    assert not observed(baseline, "claude") and not messages

    append(cr, claude(now + 2, claude_region, error=False), claude(now + 3, claude_edge))
    append(cd, codex(now + 1, openai_region, event=False), codex(now + 2, "HTTP 429"))
    first = w.check(names, state, now=now + 5, sender=sender)
    assert set(observed(first, "claude")) == {"forbidden"}
    assert set(observed(first, "openai")) == {"limit"}
    assert first["sent"] == 0 and not messages

    raw = json.dumps(claude(now + 7, claude_region)).encode("utf-8")
    with cr.open("ab") as stream:
        stream.write(raw[:40])
    partial = w.check(names, state, now=now + 8, sender=sender)
    assert partial["sent"] == 0
    with cr.open("ab") as stream:
        stream.write(raw[40:] + b"\n")
    append(cd, codex(now + 9, openai_region))
    found = w.check(names, state, now=now + 10, sender=sender)
    assert found["sent"] == 2 and len(messages) == 2
    assert all("Проверь доступность" in text for text in messages)
    assert all("TEST_DO_NOT_COPY" not in text and "unsupported_country_region_territory" not in text
               for text in messages)

    append(cd, codex(now + 11, openai_region))
    assert w.check(names, state, now=now + 15, sender=sender)["sent"] == 0
    assert len(messages) == 2

    old_copy = cr.with_name("old-copy.jsonl")
    append(old_copy, claude(now - 1800, claude_region))
    assert w.check(names, state, now=now + 698, sender=sender)["sent"] == 0
    append(cd, codex(now + 700, openai_region))
    assert w.check(names, state, now=now + 702, sender=sender)["sent"] == 1
    assert len(messages) == 3

    app = d.app
    app.config.update(TESTING=True)
    client = app.test_client()
    with patch.object(d.cfg, "AI_ACCESS_WATCH_STATE_DIR", str(state), create=True):
        assert client.get("/api/xkeen/ai-access-monitor").status_code == 302
        with client.session_transaction() as session:
            session["logged_in"] = True
        payload = client.get("/api/xkeen/ai-access-monitor").get_json()
        assert payload["available"]
        assert payload["providers"]["openai"]["observed"]["region"] > 0
        assert set(payload["providers"]["claude"]) == {"sources", "errors", "observed", "last_error"}
        assert payload["providers"]["openai"]["last_error"]["codes"] == ["HTTP 403", "unsupported_country_region_territory"]
        assert "TEST_DO_NOT_COPY" not in json.dumps(payload)

print("test_ai_access_watch_offline: OK")
