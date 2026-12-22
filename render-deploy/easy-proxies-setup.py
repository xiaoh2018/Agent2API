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


def config_yaml(port, mgmt_port, source_lines, geoip, mgmt_enabled=True, skip_cert_verify=False, sticky=False, pool_mode="latency"):
    lines = [
        "mode: pool",
        "log_level: warn",
        f"skip_cert_verify: {'true' if skip_cert_verify else 'false'}",
        "listener:",
        "  address: 127.0.0.1",
        f"  port: {port}",
        "pool:",
        f"  mode: {pool_mode}",
        "  failure_threshold: 3",
        "  blacklist_duration: 6h",
        "  transient_cooldown: 60s",
        "  rate_limit_cooldown: 2h",
        "  retry_enabled: true",
        "  retry_attempts: 3",
        "sticky:",
        "  session_enabled: true",
        "  session_ttl: 24h",
        f"  enabled: {'true' if sticky else 'false'}",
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
        "  auto_update_enabled: false",
        "  auto_update_interval: 24h",
        "subscription_refresh:",
        "  enabled: true",
        "  interval: 6h",
    ]
    if PASSWORD:
        # Insert auth after listener port; empty password = no-auth pool.
        idx=lines.index(f"  port: {port}")+1
        lines[idx:idx]=[f"  username: {q(USERNAME)}", f"  password: {q(PASSWORD)}"]
    lines += source_lines
    return "\n".join(lines) + "\n"


USER_AGENTS = [
    # Providers return different formats per UA: Clash UAs get Clash YAML
    # (few bare URIs), generic UAs get base64 URI lists. Try all and keep
    # whichever yields the most node URIs.
    "easy_proxies-setup",
    "v2rayN/6.60",
    "ClashMeta/1.18.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36",
]


def _parse_uris(raw):
    if "://" not in raw:
        try:
            padded = raw.strip() + "=" * (-len(raw.strip()) % 4)
            raw = base64.b64decode(padded).decode("utf-8", "ignore")
        except Exception:
            pass
    return URI_RE.findall(raw)


def fetch_subscription(url):
    best = []
    last_err = None
    for ua in USER_AGENTS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8", "ignore")
            uris = _parse_uris(raw)
            if len(uris) > len(best):
                best = uris
            if len(best) >= 20:
                break
        except Exception as e:  # some providers 403 unknown clients; try next UA
            last_err = e
    if not best and last_err is not None:
        raise last_err
    return best


def node_name(uri):
    frag = urllib.parse.urlparse(uri).fragment
    return urllib.parse.unquote(frag or "")


def main():
    if not SUB_URLS:
        print("[easy-proxies] no subscription URL set, skipping sidecar")
        return 0
    if not PASSWORD:
        print("[easy-proxies] EASY_PROXIES_PASSWORD not set, pools run without auth (127.0.0.1 only)")

    main_dir = os.path.join(BASE, "main")
    us_dir = os.path.join(BASE, "us")
    os.makedirs(main_dir, exist_ok=True)
    os.makedirs(us_dir, exist_ok=True)

    # Fetch all subscriptions here so node counts can be capped: thousands
    # of nodes make health-check sweeps eat memory and traffic on a 512MB
    # free instance. Caps are env-tunable; nodes refresh on container start.
    main_cap = int(os.environ.get("EASY_PROXIES_MAIN_CAP", "300"))
    us_cap = int(os.environ.get("EASY_PROXIES_US_CAP", "200"))
    per_sub = []
    for url in SUB_URLS:
        try:
            per_sub.append(fetch_subscription(url))
        except Exception as e:
            print(f"[easy-proxies] subscription fetch failed (skipping): {e}", file=sys.stderr)
            per_sub.append([])
    # Round-robin interleave so the cap keeps nodes from every subscription.
    uris = []
    seen = set()
    for i in range(max((len(s) for s in per_sub), default=0)):
        for s in per_sub:
            if i < len(s) and s[i] not in seen:
                seen.add(s[i])
                uris.append(s[i])
    us_uris = [u for u in uris if US_PATTERNS.search(node_name(u))]
    print(f"[easy-proxies] subscription nodes={len(uris)} us_nodes={len(us_uris)} caps main={main_cap} us={us_cap}")

    if len(uris) >= 20:
        with open(os.path.join(main_dir, "nodes.txt"), "w") as f:
            f.write("\n".join(uris[:main_cap]) + "\n")
        main_source = ["nodes_file: nodes.txt"]
    else:
        # All fetches failed: let easy_proxies fetch subscriptions itself.
        main_source = ["subscriptions:"] + [f"  - {q(u)}" for u in SUB_URLS]
    main_enabled = os.environ.get("EASY_PROXIES_MAIN_ENABLED", "true").strip().lower() not in ("false", "0", "no", "off")
    if main_enabled:
        with open(os.path.join(main_dir, "config.yaml"), "w") as f:
            f.write(config_yaml(2323, 9091, main_source, geoip=False))
        print(f"[easy-proxies] main pool config written (127.0.0.1:2323, {len(SUB_URLS)} subscriptions)")
    else:
        stale = os.path.join(main_dir, "config.yaml")
        if os.path.exists(stale):
            os.remove(stale)
        print("[easy-proxies] main pool disabled by EASY_PROXIES_MAIN_ENABLED")
    us_uris = us_uris[:us_cap]
    if us_uris:
        with open(os.path.join(us_dir, "nodes.txt"), "w") as f:
            f.write("\n".join(us_uris) + "\n")
        with open(os.path.join(us_dir, "config.yaml"), "w") as f:
            # Management UI off for US pool: its 9092 listener collided
            # with the main instance and caused a restart loop.
            # US nodes failed TLS verification (UnknownIssuer) in panel test;
            # many airport US nodes use self-signed certs, skip verify here only.
            # Sequential (round-robin) scheduling, not latency: per-account
            # sessions (username agent.<acctN>) pin to the node picked when
            # the session is created, and latency mode picks the same fastest
            # node for every new session, so acct1/acct2 tested identical
            # (136.0.42.109 twice, 2026-12-22). Round-robin gives each new
            # session the next healthy node, so accounts land on different
            # nodes until the healthy set wraps. Legacy source-IP sticky
            # port (2325) stays off: all panel entries share 127.0.0.1 as
            # source, so it cannot distinguish accounts.
            f.write(config_yaml(2324, 9092, ["nodes_file: nodes.txt"], geoip=False, mgmt_enabled=False, skip_cert_verify=True, sticky=False, pool_mode="sequential"))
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
