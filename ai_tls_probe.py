"""Create a bounded, credential-free TLS report on the device being checked."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import socket
import ssl
import time


TLS_HOSTS = {
    "openai": ("chatgpt.com", "api.openai.com"),
    "antigravity": ("daily-cloudcode-pa.googleapis.com", "cloudcode-pa.googleapis.com", "aicode.googleapis.com"),
    "claude": ("claude.ai", "api.anthropic.com"),
}
REPORT_VERSION = 1
RESULTS = {"ok", "dns", "timeout", "certificate", "tls", "tcp"}
VERSIONS = {"TLSv1.2", "TLSv1.3"}
FAMILIES = {"IPv4", "IPv6"}


def validate_report(data, expected_provider=None, *, now=None):
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != REPORT_VERSION:
        raise ValueError("Invalid report version")
    provider = data.get("provider")
    if not isinstance(provider, str) or provider not in TLS_HOSTS or expected_provider not in (None, provider):
        raise ValueError("Unsupported report provider")
    device = data.get("device")
    if (not isinstance(device, str) or not 1 <= len(device) <= 64
            or not device.strip() or any(not (char.isalnum() or char in " ._-") for char in device)):
        raise ValueError("Invalid device label")
    measured_at = data.get("measured_at")
    now = time.time() if now is None else now
    if type(measured_at) is not int or not 1_577_836_800 <= measured_at <= now + 60:
        raise ValueError("Invalid measurement time")
    rows = data.get("targets")
    hosts = TLS_HOSTS[provider]
    if not isinstance(rows, list) or len(rows) != len(hosts):
        raise ValueError("Invalid target list")
    verified = {}
    for entry in rows:
        if not isinstance(entry, dict):
            raise ValueError("Invalid target result")
        host, result = entry.get("host"), entry.get("result")
        if host not in hosts or host in verified or not isinstance(result, str) or result not in RESULTS:
            raise ValueError("Invalid target result")
        row = {"host": host, "result": result}
        if result == "ok":
            version, family, elapsed = entry.get("tls"), entry.get("family"), entry.get("elapsed_ms")
            if (not isinstance(version, str) or version not in VERSIONS or not isinstance(family, str)
                    or family not in FAMILIES or type(elapsed) is not int or not 0 <= elapsed <= 120_000):
                raise ValueError("Invalid successful handshake")
            row.update(tls=version, family=family, elapsed_ms=elapsed)
        verified[host] = row
    return {"version": REPORT_VERSION, "provider": provider, "device": device.strip(),
            "measured_at": measured_at, "targets": [verified[host] for host in hosts]}


def probe_host(host):
    started = time.monotonic()
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        # wrap_socket performs and verifies only the TLS handshake. No application bytes are sent.
        with socket.create_connection((host, 443), timeout=5) as connection:
            family = "IPv6" if connection.family == socket.AF_INET6 else "IPv4"
            with context.wrap_socket(connection, server_hostname=host) as tls:
                return {"host": host, "result": "ok", "tls": tls.version(), "family": family,
                        "elapsed_ms": round((time.monotonic() - started) * 1000)}
    except ssl.SSLCertVerificationError:
        result = "certificate"
    except socket.gaierror:
        result = "dns"
    except TimeoutError:
        result = "timeout"
    except ssl.SSLError:
        result = "tls"
    except OSError:
        result = "tcp"
    return {"host": host, "result": result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=TLS_HOSTS, default="openai")
    parser.add_argument("--device", default=socket.gethostname())
    parser.add_argument("--output", type=Path, default=Path("xkeen-tls-report.json"))
    args = parser.parse_args()
    hosts = TLS_HOSTS[args.provider]
    with ThreadPoolExecutor(max_workers=len(hosts)) as pool:
        rows = list(pool.map(probe_host, hosts))
    report = validate_report({"version": REPORT_VERSION, "provider": args.provider, "device": args.device,
                              "measured_at": int(time.time()), "targets": rows})
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(args.output.resolve())


if __name__ == "__main__":
    main()
