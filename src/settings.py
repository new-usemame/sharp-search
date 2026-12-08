"""Settings, from an optional TOML file and the environment. With none set, sharp-search behaves as upstream does:
direct connections and Safari's fingerprint.

The file is $SHARP_CONFIG, or ~/.config/sharp-search/config.toml. Each key can also be set as SHARP_<KEY> in the
environment (lists as comma-separated values, numbers and booleans as text).
"""

import os
import subprocess
import sys
import threading

try:
    import tomllib
except ImportError:  # Python < 3.11
    tomllib = None

DEFAULTS = {
    # HTTP(S) proxy URLs. Search engines rotate through them; fetches use them as `fetch_egress` says.
    "proxies": [],
    # A command that prints proxy URLs, one per line, so credentials can stay out of this file. Run once.
    "proxy_command": "",
    # Where search-engine requests go when proxies exist: "proxy" or "direct".
    "search_egress": "proxy",
    # Where page fetches go: "direct", "proxy", or "auto" (direct first, then a proxy when a site refuses, and always
    # a proxy for `proxy_hosts` and for a host fetched more than `bulk_per_host` times in 10 minutes).
    "fetch_egress": "auto",
    "proxy_hosts": ["google.com", "youtube.com", "bing.com", "duckduckgo.com", "yahoo.com", "brave.com"],
    "bulk_per_host": 20,
    # SearXNG engines to query (native mode). Through a pool of VPN exits on 2026-12-08, eight queries each: Yandex 8/8
    # with the most relevant results, Bing 8/8 but mostly sites' home pages, DuckDuckGo 7/8, Mojeek 6/8, Google 5/8
    # with its result links broken (http:///url?...), Yahoo 0/8 (SearXNG's parser fails on its pages), Qwant and
    # Startpage 0/8 (refused every exit). On 45 real research questions, Yandex+DuckDuckGo+Mojeek put 0.50 of the
    # answer facts in the top five snippets, adding Bing 0.48, Bing+DuckDuckGo+Google+Mojeek 0.42.
    "engines": ["yandex", "duckduckgo", "mojeek"],
    # Seconds SearXNG rests a whole engine after it refuses. 0 with a proxy pool, where metasearch.py rests only the
    # engine-and-exit pair; SearXNG's own default (minutes to a day) suits one fixed address.
    "engine_rest": 0,
    # Browser fingerprints to try, in order, when a site refuses the first.
    "impersonate": ["safari", "chrome", "firefox"],
    # A Lightpanda binary, tried for pages that need JavaScript but don't block bots.
    "lightpanda": "",
    # The hand-off for pages only a real browser can read: a command (run without a shell; {url} is replaced, or the
    # URL is appended) that prints JSON
    # {"url", "title", "html"} (or {"error"}). Empty to disable.
    "browser_command": "",
    "browser_timeout": 45,
    # Fall back to the Wayback Machine's latest copy when the live page can't be read.
    "archive": True,
    "cache_dir": "~/.cache/sharp-search",
    "cache_ttl": 21600,
    "fail_ttl": 600,
    # Seconds between requests to one host, across all clients of one server.
    "host_interval": 1.0,
    # Top results a search reads for passages when the caller doesn't say (0: snippets only, as upstream). On 45 real
    # research questions (2026-12-08), passages from the top three pages held 0.76 of the answer facts in about 4,900
    # characters, against 0.55 for snippets alone; reading costs about 2 seconds more.
    "search_read": 3,
    "http_host": "127.0.0.1",
    "http_port": 8080,
}

_lock = threading.Lock()
_values = None
_proxies = None


def _coerce(default, text):
    if isinstance(default, bool):
        return text.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(default, int):
        return int(text)
    if isinstance(default, float):
        return float(text)
    if isinstance(default, list):
        return [part.strip() for part in text.split(",") if part.strip()]
    return text


def load():
    global _values
    with _lock:
        if _values is not None:
            return _values
        values = dict(DEFAULTS)
        path = os.environ.get("SHARP_CONFIG") or os.path.expanduser("~/.config/sharp-search/config.toml")
        if tomllib and os.path.isfile(path):
            with open(path, "rb") as file:
                for key, value in tomllib.load(file).items():
                    if key in DEFAULTS:
                        values[key] = value
                    else:
                        print(f"sharp-search: unknown setting {key!r} in {path}", file=sys.stderr)
        for key, default in DEFAULTS.items():
            text = os.environ.get("SHARP_" + key.upper())
            if text is not None:
                values[key] = _coerce(default, text)
        values["cache_dir"] = os.path.expanduser(values["cache_dir"])
        _values = values
        return values


def get(key):
    return load()[key]


def proxies():
    """The proxy pool: `proxies` plus the lines `proxy_command` prints (run once)."""
    global _proxies
    with _lock:
        if _proxies is not None:
            return _proxies
    found = list(get("proxies"))
    command = get("proxy_command")
    if command:
        try:
            out = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=120).stdout
            found += [line.strip() for line in out.splitlines() if line.strip().startswith(("http://", "https://", "socks5://", "socks5h://"))]
        except Exception as error:
            print(f"sharp-search: proxy_command failed: {error}", file=sys.stderr)
    with _lock:
        _proxies = found
    return found
