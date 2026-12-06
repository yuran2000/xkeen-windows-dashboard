# -*- coding: utf-8 -*-
"""Offline cases for published region changes and the read-only AI route view."""

from pathlib import Path
import tempfile
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ai_region_watch as regions
import dashboard as d


COUNTRIES = ["Albania", "Australia", "Canada", "United Kingdom"] + [
    f"Fictional territory {index}" for index in range(110)
]


def page(provider, countries):
    items = "".join(f"<li>{country}</li>" for country in countries)
    if provider == "antigravity":
        return ('<h2 id="what-is-google-antigravitys-geographical-availability">Regions</h2>'
                f'<details><ul>{items}</ul></details><h2>Other questions</h2>'
                '<ul><li>Not part of the list</li></ul>')
    if provider == "claude":
        return ('<ul><li>Not part of the list</li></ul>'
                '<p>Countries and regions where we currently offer access to our products and services:</p>'
                f'<ul>{items}</ul><ul><li>Not part of the list</li></ul>')
    return '<h1>List of supported countries</h1><p>Overview</p><p>' + '<br/>'.join(countries) + '</p>'


urls = {value["url"]: key for key, value in regions.AI_PROVIDERS.items()}
cases = {key: page(key, COUNTRIES) for key in regions.AI_PROVIDERS}
for key, document in cases.items():
    names = regions.parse_regions(key, document)
    assert len(names) == len(COUNTRIES)
    assert "not part of the list" not in names

calls = []


def download(url):
    calls.append(url)
    return cases[urls[url]]


with tempfile.TemporaryDirectory() as folder:
    cache = Path(folder) / "regions.json"
    initial = 1_000_000
    state = regions.region_status(cache, download=download, now=initial)
    assert len(calls) == 3 and set(calls) == set(urls)
    assert all(record["available"] and not record["changed_at"] for record in state.values())

    regions.region_status(cache, download=download, now=initial + 900)
    assert len(calls) == 3
    next_at = initial + regions.REGULAR_INTERVAL
    cases["antigravity"] = page("antigravity", list(reversed(COUNTRIES)))
    cases["claude"] = page("claude", COUNTRIES[:-1] + ["New territory"])
    cases["openai"] = "<html><title>Proxy error</title></html>"
    state = regions.region_status(cache, download=download, now=next_at)
    assert state["antigravity"]["available"] and not state["antigravity"]["changed_at"]
    assert state["claude"]["changed_at"] == next_at
    assert (state["claude"]["added"], state["claude"]["removed"]) == (1, 1)
    assert not state["openai"]["available"] and state["openai"]["checked_at"] == initial
    assert not state["openai"]["changed_at"]
    cases["openai"] = page("openai", COUNTRIES)
    calls.clear()
    recovered = regions.region_status(cache, download=download, now=next_at + regions.RETRY_INTERVAL)
    assert len(calls) == 1 and urls[calls[0]] == "openai"
    assert recovered["openai"]["available"] and not recovered["openai"]["changed_at"]
    assert recovered["claude"]["changed_at"] == next_at

router_config = {"routing": {"rules": [
    {"domain": ["domain:openai.com"], "outboundTag": "GENERAL", "inboundTag": ["tproxy"]},
    {"domain": ["full:chatgpt.com"], "outboundTag": "MISSING", "sourceIP": ["192.168.1.20/32"]},
    {"domain": ["full:chatgpt.com"], "outboundTag": "NOT-A-CLIENT", "inboundTag": ["admin"]},
]}}
d.app.config.update(TESTING=True)
client = d.app.test_client()
with patch.multiple(d, keenetic_load_json=lambda path: router_config,
                    keenetic_get_outbounds=lambda: [{"tag": "GENERAL"}],
                    ai_region_status=lambda path: recovered):
    assert client.get("/api/xkeen/ai-region-status").status_code == 302
    assert client.get("/api/xkeen/ai-route-check/openai").status_code == 302
    with client.session_transaction() as state:
        state["logged_in"] = True
    assert client.get("/api/xkeen/ai-region-status").get_json()["providers"] == recovered
    assert client.get("/api/xkeen/ai-route-check/example.invalid").status_code == 404
    routes = client.get("/api/xkeen/ai-route-check/openai").get_json()["domains"]
    assert routes == [
        {"host":"chatgpt.com", "rules":[{"outbound":"MISSING", "exists":False, "scoped":True}]},
        {"host":"api.openai.com", "rules":[{"outbound":"GENERAL", "exists":True, "scoped":False}]},
    ]
    baseline = client.get("/api/xkeen/antigravity-diagnostics").get_json()
    assert baseline["ok"] and len(baseline["domains"]) == 3 and baseline["eligible_exits"] == []

with patch.object(d, "keenetic_load_json", return_value=None):
    assert client.get("/api/xkeen/ai-route-check/claude").status_code == 503

print("test_ai_region_watch_offline: OK")
