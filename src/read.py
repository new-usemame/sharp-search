"""Read a page by whichever route gets its text: the fetch ladder.

fetch.py reads a page the way upstream does: one Safari-like request, then link-preview user agents when refused. read()
wraps it with routes that each solve a different reason a read fails, cheapest first, and stops at the first that
returns the page's text:

  cache       a page another caller read in the last few hours (cache.py)
  site        a site's own clean source for the same content: an API, raw file or print view (sites.py)
  direct      fetch.py from this machine, Safari's fingerprint, then Chrome's and Firefox's when refused
  proxy       the same through another exit (settings: proxies), for sites that refuse this address or rate-limit it
  render      Lightpanda, a small headless browser, for pages that build their text with JavaScript
  archive     the Wayback Machine's latest copy, labelled with its date
  browser     a real browser (settings: browser_command), for pages only a real browser is let into

Each result says which route read it (`via`) and what was tried, so a caller can see why a page came back the way it did.
"""

import json
import random
import re
import shlex
import subprocess
import threading
import time
from urllib.parse import quote, urlsplit

from curl_cffi import requests

import cache
import fetch
import settings
import sites

# Text that a block page shows instead of the page. Checked only on short pages, where it can't be part of an article.
BLOCK_TEXT = re.compile(
    r"just a moment\.\.\.|attention required|access denied|verify (that )?you are (a )?human|are you a robot|"
    r"not a robot|enter the characters you see|unusual traffic|pardon our interruption|request blocked|"
    r"blocked by network security|prove your humanity|checking your browser|press (&|and) hold|"
    r"you have been blocked|captcha|please enable (javascript|js) and (disable|cookies)|"
    r"enable javascript (and cookies )?to continue|why have i been blocked|security check|js_challenge=1",
    re.I,
)
# A page this short with no other sign is probably an app shell that builds its text with JavaScript.
THIN = 400
# A page this short may be a server-rendered frame whose content scripts fill in (a docs site, a store, a forum); it is
# also rendered, and the longer text kept. On 2026-12-08 such pages were 7 of the ladder's 42 misses.
SHORT = 1500
GONE = {404, 410}


class Failed(fetch.Unreadable):
    """No route read the page. The message lists what each route met."""


# MARK: Pacing
#
# One request at a time per host, `host_interval` seconds apart, across every caller of this process: a site sees one
# polite reader, not a burst from many agents at once.

_hosts = {}
_hosts_lock = threading.Lock()
_recent = {}


def pace(url):
    host = urlsplit(url).hostname or ""
    interval = settings.get("host_interval")
    with _hosts_lock:
        now = time.monotonic()
        start = max(now, _hosts.get(host, 0))
        _hosts[host] = start + interval
        times = [t for t in _recent.get(host, []) if now - t < 600]
        times.append(now)
        _recent[host] = times
    if start > now:
        time.sleep(start - now)
    return len(times)


def proxy_hosts(host):
    return any(host == h or host.endswith("." + h) for h in settings.get("proxy_hosts"))


def pick_proxy(avoid=()):
    pool = [p for p in settings.proxies() if p not in avoid]
    return random.choice(pool) if pool else None


# MARK: Judging a result


def blocked_text(page):
    text = (page.get("text") or "")[:4000]
    title = page.get("title") or ""
    if len(page.get("text") or "") < 4000 and (BLOCK_TEXT.search(text) or BLOCK_TEXT.search(title)):
        return True
    return title.strip().lower() in ("just a moment...", "access denied", "attention required! | cloudflare", "robot check", "403 forbidden")


def thin(page):
    return len((page.get("text") or "").strip()) < THIN or page.get("sparse")


def good(page):
    return page and not blocked_text(page) and not thin(page)


# MARK: Routes


def direct(url, proxy=None, deadline=None):
    """fetch.py with Safari's fingerprint, then the others in settings.impersonate when the site refuses."""
    last = None
    for name in settings.get("impersonate"):
        left = (deadline - time.monotonic()) if deadline else fetch.TIMEOUT
        if left < 3:
            break
        try:
            page = fetch.fetch(url, impersonate=name, proxy=proxy, timeout=min(fetch.TIMEOUT, left))
        except fetch.Blocked as error:
            last = error
            continue
        if blocked_text(page):
            last = fetch.Blocked("could not load the page: blocked by a bot check")
            continue
        return page
    raise last or fetch.Unreadable("could not load the page: out of time")


def render(url, proxy=None):
    """Lightpanda's Markdown of the page after its scripts run."""
    binary = settings.get("lightpanda")
    if not binary:
        return None
    command = [binary, "fetch", "--dump", "markdown", "--wait-ms", "5000", "--http-timeout", "15000",
               "--terminate-ms", "20000", "--block-private-networks", "--log-level", "fatal"]
    if proxy:
        command += ["--http-proxy", proxy]
    try:
        out = subprocess.run(command + [url], capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise fetch.Unreadable("the page's scripts did not finish")
    if out.returncode:
        raise fetch.Unreadable("could not render the page")
    text = out.stdout.decode("utf-8", errors="replace").strip()
    title = ""
    match = re.match(r"# (.+)\n", text)
    if match:
        title = match.group(1).strip()
    return {"url": url, "title": title, "text": text}


def archive(url):
    """The Wayback Machine's latest copy of the page, as the page's own HTML (id_), labelled with its date."""
    with requests.Session(impersonate="safari") as session:
        try:
            answer = session.get("https://archive.org/wayback/available?url=" + quote(url, safe=""), timeout=15).json()
        except Exception:
            raise fetch.Unreadable("the archive did not answer")
    snapshot = (answer.get("archived_snapshots") or {}).get("closest") or {}
    if not snapshot.get("available") or not str(snapshot.get("status", "200")).startswith("2"):
        raise fetch.Unreadable("the archive has no copy")
    stamp = snapshot["timestamp"]
    page = fetch.fetch(f"https://web.archive.org/web/{stamp}id_/{url}")
    page["url"] = url
    page["archived"] = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}"
    return page


def browser(url):
    """The page as a real browser shows it, through settings.browser_command."""
    command = settings.get("browser_command")
    if not command:
        return None
    try:
        argv = [part.replace("{url}", url) for part in shlex.split(command)]
        if not any("{url}" in part for part in shlex.split(command)):
            argv.append(url)
        out = subprocess.run(argv, capture_output=True, timeout=settings.get("browser_timeout") + 30)
        answer = json.loads(out.stdout.decode("utf-8", errors="replace") or "{}")
    except Exception as error:
        raise fetch.Unreadable(f"the browser did not answer: {error}")
    if answer.get("error") or not answer.get("html"):
        raise fetch.Unreadable(f"the browser could not read the page: {answer.get('error') or 'empty'}")
    title, text = fetch.page_text(answer["html"].encode("utf-8"), answer.get("url") or url, "utf-8")
    return {"url": answer.get("url") or url, "title": title or answer.get("title") or "", "text": text}


# MARK: The ladder


def read(url, fresh=False, deadline_seconds=90, use_browser=True):
    """The page at `url` as {"url", "title", "text", "via", "tried"}; raises Failed with what each route met."""
    # Every route gets a URL already checked to be http(s) on a public address: fetch.py checks each request it makes,
    # but the render and browser routes load the page in programs of their own.
    try:
        fetch.checked(url)
    except fetch.Unreadable as error:
        raise Failed(str(error))
    if not fresh:
        hit = cache.get(url)
        if hit:
            page, ok = hit
            if ok:
                return dict(page, via=page.get("via", "?") + " (cached)")
            raise Failed(page.get("error", "could not load the page") + " (cached failure)")
    deadline = time.monotonic() + deadline_seconds
    tried = []
    best = None

    def note(route, outcome):
        tried.append(f"{route}: {outcome}")

    def done(page, via):
        page = dict(page, via=via, tried=tried)
        page.pop("sparse", None)
        cache.put(url, page, True)
        return page

    def keep(page):
        nonlocal best
        if page and (best is None or len(page.get("text") or "") > len(best.get("text") or "")) and not blocked_text(page):
            best = page

    host = urlsplit(url).hostname or ""

    def adapters(after):
        for name, adapted in sites.routes(url, after=after):
            try:
                page = adapted()
            except Exception as error:
                note(f"site {name}", str(error)[:120])
                continue
            if page is None:
                continue
            if (page.get("text") or "").strip():
                return done(page, f"site:{name}")
            note(f"site {name}", "empty")
        return None

    # A site's own clean source.
    page = adapters(False)
    if page:
        return page

    egress = settings.get("fetch_egress")
    count = pace(url)
    proxied_first = bool(settings.proxies()) and (
        egress == "proxy" or (egress == "auto" and (proxy_hosts(host) or count > settings.get("bulk_per_host"))))
    exits = []
    if not proxied_first and egress != "proxy":
        exits.append(None)
    if settings.proxies() and egress != "direct":
        first = pick_proxy()
        exits += [first, pick_proxy(avoid=(first,))]
    gone = False
    for proxy in exits:
        route = "proxy" if proxy else "direct"
        try:
            page = direct(url, proxy=proxy, deadline=deadline)
        except fetch.Blocked as error:
            note(route, str(error))
            continue
        except fetch.Unreadable as error:
            note(route, str(error))
            if error.status in GONE:
                gone = True
                break
            if error.status is None and "not a text page" in str(error):
                raise Failed(str(error))
            if proxy is None and error.status is None:
                # A network error from here: another exit may still reach it.
                continue
            continue
        if good(page):
            if len(page.get("text") or "") < SHORT and settings.get("lightpanda") and time.monotonic() < deadline - 25:
                try:
                    rendered = render(url, proxy=proxy)
                except fetch.Unreadable as error:
                    rendered = None
                    note("render", str(error))
                if rendered and good(rendered) and len(rendered["text"]) > 1.5 * len(page["text"]):
                    note(route, f"short page ({len(page['text'])} chars)")
                    return done(rendered, "render")
            return done(page, route)
        keep(page)
        note(route, "thin page (needs scripts?)" if thin(page) else "block page")
        if thin(page):
            break  # Another exit returns the same app shell; scripts are the fix.

    if not gone:
        page = adapters(True)
        if page:
            return page

    if not gone and best is not None and thin(best) and time.monotonic() < deadline:
        try:
            page = render(url, proxy=None if not proxied_first else pick_proxy())
            if page is not None:
                if good(page):
                    return done(page, "render")
                keep(page)
                note("render", "thin page")
        except fetch.Unreadable as error:
            note("render", str(error))

    if settings.get("archive") and time.monotonic() < deadline:
        try:
            page = archive(url)
            if good(page):
                return done(page, f"archive ({page['archived']})")
            note("archive", "thin page")
        except fetch.Unreadable as error:
            note("archive", str(error))

    if use_browser and not gone and settings.get("browser_command") and time.monotonic() < deadline:
        try:
            page = browser(url)
            if page and good(page):
                return done(page, "browser")
            keep(page)
            note("browser", "thin or block page")
        except fetch.Unreadable as error:
            note("browser", str(error))

    if best is not None and not blocked_text(best) and (best.get("text") or "").strip():
        return done(best, "best effort (short page)")
    message = "; ".join(tried) or "could not load the page"
    cache.put(url, {"error": message}, False)
    raise Failed(message)
