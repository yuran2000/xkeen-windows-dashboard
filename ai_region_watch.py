"""Compare only the published supported-region lists for the AI diagnostics panel."""

from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import tempfile
from threading import Lock
import time
import unicodedata

from ai_tls_probe import TLS_HOSTS


AI_PROVIDERS = {
    "antigravity": {
        "name": "Antigravity",
        "url": "https://antigravity.google/docs/faq/",
        "anchor": "#what-is-google-antigravitys-geographical-availability",
        "status_url": "",
        "hosts": TLS_HOSTS["antigravity"],
    },
    "claude": {
        "name": "Claude",
        "url": "https://www.anthropic.com/legal/supported-regions",
        "anchor": "",
        "status_url": "https://status.claude.com/",
        "hosts": TLS_HOSTS["claude"],
    },
    "openai": {
        "name": "ChatGPT / Codex",
        "url": "https://help.openai.com/en/articles/7947663-chatgpt-and-openai-api-supported-countries-and-territories",
        "anchor": "",
        "status_url": "https://status.openai.com/",
        "hosts": TLS_HOSTS["openai"],
    },
}
REGULAR_INTERVAL = 6 * 60 * 60
RETRY_INTERVAL = 15 * 60
MAX_DOCUMENT = 1024 * 1024
_LOCK = Lock()


class _RegionList(HTMLParser):
    def __init__(self, provider):
        super().__init__(convert_charrefs=True)
        self.provider = provider
        self.active = False
        self.complete = False
        self.tag = ""
        self.parts = []
        self.countries = set()

    def handle_starttag(self, tag, attrs):
        if self.complete:
            return
        if self.provider == "antigravity" and tag == "h2":
            if self.active:
                self.complete = True
                return
            self.active = dict(attrs).get("id") == AI_PROVIDERS["antigravity"]["anchor"][1:]
        if self.tag == "p" and tag == "br":
            self.parts.append("\n")
        if not self.tag and tag in ("p", "li", "h1", "h2", "h3"):
            self.tag = tag
            self.parts = []

    def handle_data(self, data):
        if self.tag:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if self.complete:
            return
        if self.provider == "claude" and tag == "ul" and self.active and self.countries:
            self.complete = True
            return
        if tag != self.tag:
            return
        self.tag = ""
        raw = "".join(self.parts)
        text = " ".join(raw.split()).casefold()
        if self.provider == "openai":
            if tag in ("h1", "h2", "h3") and text == "list of supported countries":
                self.active = True
            if self.active and tag == "p" and raw.count("\n") >= 20:
                self.countries.update(raw.split("\n"))
                self.complete = True
        elif self.provider == "claude" and tag == "p":
            if text == "countries and regions where we currently offer access to our products and services:":
                self.active = True
        elif self.active and tag == "li":
            self.countries.add(raw)


def parse_regions(provider, html):
    parser = _RegionList(provider)
    parser.feed(html)
    parser.close()
    countries = {
        " ".join(unicodedata.normalize("NFKC", value).split()).casefold()
        for value in parser.countries if value.strip()
    }
    # Keep the last known list when a redesign or an intermediary serves a different page.
    anchors = {"albania", "australia", "canada", "united kingdom"}
    if (not parser.complete or not 100 <= len(countries) <= 320
            or not anchors.issubset(countries) or any(len(name) > 85 for name in countries)):
        raise ValueError("Unrecognized supported-region list")
    return countries


def _download(url):
    try:
        import requests
    except ImportError as exc:
        raise OSError("HTTP client unavailable") from exc
    try:
        with requests.Session() as session:
            session.trust_env = False
            with session.get(url, headers={"Accept": "text/html", "Accept-Language": "en-US,en;q=0.8"},
                             timeout=(4, 5), allow_redirects=False, stream=True) as response:
                if response.status_code != 200 or "text/html" not in response.headers.get("Content-Type", "").lower():
                    raise ValueError("Public policy page unavailable")
                body = bytearray()
                for chunk in response.iter_content(chunk_size=16384):
                    body.extend(chunk)
                    if len(body) > MAX_DOCUMENT:
                        raise ValueError("Public policy page too large")
    except requests.RequestException as exc:
        raise OSError("Public policy request failed") from exc
    return body.decode("utf-8", errors="replace")


def _refresh(provider, record, now, download):
    try:
        countries = parse_regions(provider, download(AI_PROVIDERS[provider]["url"]))
    except (OSError, ValueError):
        return {**record, "attempted_at": now, "available": False}
    previous = set(record.get("countries", []))
    update = {**record, "countries": sorted(countries), "attempted_at": now,
              "checked_at": now, "available": True}
    if previous and previous != countries:
        update.update(changed_at=now, added=len(countries - previous), removed=len(previous - countries))
    return update


def _read_cache(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    records = {}
    for key in AI_PROVIDERS:
        record = data.get(key)
        if not isinstance(record, dict):
            continue
        countries = record.get("countries", [])
        if not isinstance(countries, list) or not all(isinstance(item, str) for item in countries):
            continue
        fields = ("attempted_at", "checked_at", "changed_at", "added", "removed")
        if any(type(record.get(field, 0)) not in (int, float) for field in fields):
            continue
        records[key] = record
    return records


def _save_cache(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def region_status(path, *, download=None, now=None):
    """Refresh due sources once and return a small summary for the logged-in panel."""
    now = time.time() if now is None else now
    download = download or _download
    path = Path(path)
    with _LOCK:
        records = _read_cache(path)
        due = []
        for key in AI_PROVIDERS:
            record = records.get(key, {})
            ttl = REGULAR_INTERVAL if record.get("available") else RETRY_INTERVAL
            if not 0 <= now - record.get("attempted_at", 0) < ttl or key not in records:
                due.append(key)
        if due:
            with ThreadPoolExecutor(max_workers=len(due)) as pool:
                tasks = {key: pool.submit(_refresh, key, records.get(key, {}), now, download) for key in due}
                records.update({key: task.result() for key, task in tasks.items()})
            _save_cache(path, records)
        return {
            key: {
                "name": source["name"], "policy_url": source["url"] + source["anchor"],
                "status_url": source["status_url"], "available": bool(records[key].get("available")),
                **{field: records[key].get(field, 0) for field in ("checked_at", "changed_at", "added", "removed")},
            }
            for key, source in AI_PROVIDERS.items()
        }
