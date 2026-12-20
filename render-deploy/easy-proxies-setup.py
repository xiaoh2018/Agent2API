#!/usr/bin/env python3
"""Generate easy_proxies configs (main pool + US pool) from env vars.

Secrets come from Render env only and are written to /data (ephemeral,
regenerated every start), never to the repo.
"""
import base64
import json
import os
import re
import sys
import urllib.parse
import urllib.request

def _sub_urls():
    raw = os.environ.get("EASY_PROXIES_SUBSCRIPTION_URLS", "") or os.environ.get(
        "EASY_PROXIES_SUBSCRIPTION_URL", ""
    )
    return [u.strip() for u in re.split(r"[\s,;]+", raw) if u.strip()]


SUB_URLS = _sub_urls()
USERNAME = os.environ.get("EASY_PROXIES_USERNAME", "agent").strip() or "agent"
PASSWORD = os.environ.get("EASY_PROXIES_PASSWORD", "")
BASE = os.path.join(os.environ.get("AGENT2API_PROXY_HOME", "/data"), "easy-proxies")

US_PATTERNS = re.compile(
    r"美国|🇺🇸|\bUS\b|USA|United States|洛杉矶|纽约|圣何塞|西雅图|芝加哥|达拉斯|"
    r"迈阿密|弗吉尼亚|波特兰|凤凰城|拉斯维加斯|休斯顿|亚特兰大|丹佛|盐湖城|"
    r"Los Angeles|New York|San Jose|Seattle|Chicago|Dallas|Miami|Virginia|"
    r"Portland|Phoenix|Las Vegas|Houston|Atlanta|Denver",
    re.IGNORECASE,
)
URI_RE = re.compile(r"(?:vless|vmess|trojan|ss|hysteria2|hy2|tuic|anytls|socks5|https?)://\S+")


def q(s):
    return json.dumps(s, ensure_ascii=False)


def config_yaml(port, mgmt_port, source_lines, geoip, mgmt_enabled=True, skip_cert_verify=False):
    lines = [
        "mode: pool",
        "log_level: info",
        f"skip_cert_verify: {'true' if skip_cert_verify else 'false'}",
        "listener:",
        "  address: 127.0.0.1",
        f"  port: {port}",
        f"  username: {q(USERNAME)}",
        f"  password: {q(PASSWORD)}",
        "pool:",
        "  mode: latency",
        "  failure_threshold: 3",
        "  blacklist_duration: 6h",
        "  transient_cooldown: 60s",
        "  rate_limit_cooldown: 2h",
        "  retry_enabled: true",
        "  retry_attempts: 3",
        "sticky:",
        "  session_enabled: true",
        "  session_ttl: 24h",
        "  enabled: false",
        "management:",
        f"  enabled: {'true' if mgmt_enabled else 'false'}",
        f"  listen: 127.0.0.1:{mgmt_port}",
        "  probe_target: http://cp.cloudflare.com/generate_204",
        f"  password: {q(PASSWORD)}",
        "dns:",
        "  server: 1.1.1.1",
        "  fallback_servers: [8.8.8.8]",
        "  port: 53",
        "  strategy: prefer_ipv4",
        "geoip:",
        f"  enabled: {'true' if geoip else 'false'}",
        '  database_path: "./GeoLite2-Country.mmdb"',
        "  auto_update_enabled: true",
        "  auto_update_interval: 24h",
        "subscription_refresh:",
        "  enabled: true",
        "  interval: 6h",
    ]
    lines += source_lines
    return "\n".join(lines) + "\n"


def fetch_subscription(url):
    req = urllib.request.Request(url, headers={"User-Agent": "easy_proxies-setup"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read().decode("utf-8", "ignore")
    if "://" not in raw:
        try:
            padded = raw.strip() + "=" * (-len(raw.strip()) % 4)
            raw = base64.b64decode(padded).decode("utf-8", "ignore")
        except Exception:
            pass
    return URI_RE.findall(raw)


def node_name(uri):
    frag = urllib.parse.urlparse(uri).fragment
    return urllib.parse.unquote(frag or "")


def main():
    if not SUB_URLS:
        print("[easy-proxies] no subscription URL set, skipping sidecar")
        return 0
    if not PASSWORD:
        print("[easy-proxies] EASY_PROXIES_PASSWORD not set, skipping sidecar", file=sys.stderr)
        return 0

    main_dir = os.path.join(BASE, "main")
    us_dir = os.path.join(BASE, "us")
    os.makedirs(main_dir, exist_ok=True)
    os.makedirs(us_dir, exist_ok=True)

    sub_lines = ["subscriptions:"] + [f"  - {q(u)}" for u in SUB_URLS]
    with open(os.path.join(main_dir, "config.yaml"), "w") as f:
        f.write(config_yaml(2323, 9091, sub_lines, geoip=True))
    print(f"[easy-proxies] main pool config written (127.0.0.1:2323, {len(SUB_URLS)} subscriptions)")

    uris = []
    for url in SUB_URLS:
        try:
            uris += fetch_subscription(url)
        except Exception as e:
            print(f"[easy-proxies] subscription fetch for US filter failed: {e}", file=sys.stderr)
    uris = list(dict.fromkeys(uris))
    us_uris = [u for u in uris if US_PATTERNS.search(node_name(u))]
    print(f"[easy-proxies] subscription nodes={len(uris)} us_nodes={len(us_uris)}")
    if us_uris:
        with open(os.path.join(us_dir, "nodes.txt"), "w") as f:
            f.write("\n".join(us_uris) + "\n")
        with open(os.path.join(us_dir, "config.yaml"), "w") as f:
            # Management UI off for US pool: its 9092 listener collided
            # with the main instance and caused a restart loop.
            # US nodes failed TLS verification (UnknownIssuer) in panel test;
            # many airport US nodes use self-signed certs, skip verify here only.
            f.write(config_yaml(2324, 9092, ["nodes_file: nodes.txt"], geoip=False, mgmt_enabled=False, skip_cert_verify=True))
        print("[easy-proxies] US pool config written (127.0.0.1:2324)")
    else:
        # Remove stale US config so entrypoint does not start an empty pool.
        try:
            os.remove(os.path.join(us_dir, "config.yaml"))
        except FileNotFoundError:
            pass
        print("[easy-proxies] no US nodes matched by name, US pool not started")
    return 0


if __name__ == "__main__":
    sys.exit(main())
