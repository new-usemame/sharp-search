"""MCP server with two tools: search, backed by SearXNG (in this process when installed natively, see metasearch.py,
or on loopback in the container), and fetch, backed by the fetch ladder in read.py.

Serves MCP over stdio (newline-delimited JSON-RPC), or with --http over Streamable HTTP at /mcp on settings.http_host and
settings.http_port (127.0.0.1:8080 unless configured). The HTTP server also answers plain GET /read?url=&find= and
GET /search?q=&limit= with JSON, for scripts and the `sharp` command.
With --no-fallbacks, a blocked page isn't fetched again with other user agents: see Fallbacks in fetch.py.
Usage: server.py [--http] [--no-fallbacks]
"""

import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import fetch
import metasearch
import passages
import read
import settings

SEARXNG = "/usr/local/searxng"
SEARXNG_PORT = 8888
HTTP_PORT = 8080
DEFAULT_LIMIT = 8
MAX_LIMIT = 20
MAX_SNIPPET = 500
PAGE_CHARACTERS = 40000
KEPT_PAGES = 16
# Concurrent tool calls. SearXNG idles at about 140 MB, and a fetch uses up to 75 MB.
WORK = threading.BoundedSemaphore(4)
MAX_BODY = 1 << 20
# Concurrent HTTP connections; more are closed at once. Tool calls also wait on WORK.
MAX_CLIENTS = 128
# Seconds a client has to send a whole request (line, headers, body), counted from when the server starts waiting for
# it, idle keep-alive time included. A client that trickles bytes can't hold a connection longer than this.
REQUEST_SECONDS = 20

# Search with pages read (settings.search_read pages by default): how much of each page to keep, how long to wait.
READ_CHARACTERS = 1500
READ_WAIT = 8.0
READERS = ThreadPoolExecutor(max_workers=8, thread_name_prefix="read")

TOOLS = [
    {
        "name": "search",
        "description": "Search the web. Returns the title, URL and snippet of each result, and for the top results the passages of the page itself that match the query (or `find`), which usually hold the answer without a fetch. Set read to 0 for snippets only (faster).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query"},
                "limit": {"type": "number", "description": f"Maximum number of results (default {DEFAULT_LIMIT}, at most {MAX_LIMIT})"},
                "read": {"type": "number", "description": "How many of the top results to read for passages (default 3, at most 5; 0 for snippets only)"},
                "find": {"type": "string", "description": "What you want to know, in a few words or a question, to pick the passages by (default: the query)"},
            },
            "required": ["query"],
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": True},
    },
    {
        "name": "fetch",
        "description": "Fetch a web page or PDF as Markdown. Reads pages that other fetch tools often can't: sites behind bot checks, JavaScript apps, forums, Stack Overflow, GitHub issues and releases, X posts, Reddit. When the live page can't be read it may return an archived copy, labelled with its date. Pass find to get only the passages about what you're looking for, which costs far fewer tokens than the whole page. Long pages are split into chunks; to continue, pass the offset given at the end of the previous chunk.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "http or https URL"},
                "find": {"type": "string", "description": "What you're looking for on the page, in a few words or a question. Returns the most relevant passages (about 4,000 characters) instead of the whole page"},
                "offset": {"type": "number", "description": "Character offset to start from (default 0)"},
            },
            "required": ["url"],
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": True},
    },
]


class ToolError(Exception):
    """An error message for the agent."""


# MARK: Search

engine = None
engine_lock = threading.Lock()


def start_engine():
    global engine
    with engine_lock:
        if engine is None or engine.poll() is not None:
            env = {**os.environ, "GRANIAN_HOST": "127.0.0.1", "GRANIAN_PORT": str(SEARXNG_PORT), "SEARXNG_SECRET": secrets.token_hex(32)}
            engine = subprocess.Popen([f"{SEARXNG}/.venv/bin/granian", "searx.webapp:app"], cwd=SEARXNG, env=env, stdin=subprocess.DEVNULL)


class NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


# SearXNG answers a "!!" query with a redirect to another website. Following it would load that
# page from here, outside the checks in fetch.py.
searxng_opener = urllib.request.build_opener(NoRedirects)


def searxng(query):
    if metasearch.available():
        if query.lstrip().startswith("!!"):
            raise ToolError('"!!" shortcuts are not supported. Remove "!!" from the query')
        try:
            return metasearch.search(query)
        except Exception as error:
            raise ToolError(f"the search engine failed: {error}") from None
    start_engine()
    address = f"http://127.0.0.1:{SEARXNG_PORT}/search?" + urllib.parse.urlencode({"q": query, "format": "json"})
    # SearXNG takes a few seconds to start listening.
    deadline = time.monotonic() + 30
    while True:
        try:
            with searxng_opener.open(address, timeout=20) as answer:
                return answer.read()
        except urllib.error.HTTPError as error:
            # The error holds the open response.
            error.close()
            if 300 <= error.code < 400:
                raise ToolError('"!!" shortcuts are not supported. Remove "!!" from the query') from None
            raise ToolError(f"the search engine failed: HTTP {error.code}") from None
        except OSError as error:
            if isinstance(getattr(error, "reason", error), ConnectionRefusedError) and time.monotonic() < deadline:
                time.sleep(0.5)
                continue
            raise ToolError("the search engine is not responding") from None


def clean(text):
    line = " ".join(text.split()) if isinstance(text, str) else ""
    return line[:MAX_SNIPPET] + "…" if len(line) > MAX_SNIPPET else line


def search_answer(query, limit, pages=0, find=""):
    """SearXNG's answer for `query`, its results cut to `limit`; with `pages`, the top results also carry `passages`:
    the parts of the page itself about `find` (or the query), read in parallel. Pages not read within READ_WAIT seconds
    keep their snippet and go on loading into the cache for the next caller."""
    body = searxng(query)
    try:
        answer = json.loads(body)
    except ValueError:
        answer = None
    if not isinstance(answer, dict) or not isinstance(answer.get("results"), list):
        raise ToolError("the search engine returned an invalid response")
    answer["results"] = [item for item in answer["results"] if isinstance(item, dict) and isinstance(item.get("url"), str) and item["url"]][:limit]
    chosen = answer["results"][:max(0, pages)]
    if chosen:
        wanted = find or query
        jobs = [(item, READERS.submit(read.read, item["url"], deadline_seconds=30, use_browser=False)) for item in chosen]
        deadline = time.monotonic() + READ_WAIT
        for item, job in jobs:
            try:
                page = job.result(timeout=max(0.05, deadline - time.monotonic()))
            except Exception:
                continue
            found = passages.select(page.get("text") or "", wanted, budget=READ_CHARACTERS)
            # Engines sometimes give no title or a placeholder ("Link to reddit.com"); the page knows its own.
            title = (item.get("title") or "").strip()
            if page.get("title") and (not title or title.lower().startswith("link to ")):
                item["title"] = page["title"]
            if found:
                item["passages"] = found
                item["via"] = page.get("via")
                if page.get("archived"):
                    item["archived"] = page["archived"]
    return answer


def search_text(body, limit):
    try:
        answer = json.loads(body) if isinstance(body, (bytes, str)) else body
    except ValueError:
        answer = None
    if not isinstance(answer, dict) or not isinstance(answer.get("results"), list):
        raise ToolError("the search engine returned an invalid response")
    blocks = []
    # Answers are strings in older SearXNG versions and objects in newer ones.
    for item in answer.get("answers") or []:
        if text := clean(item.get("answer") if isinstance(item, dict) else item):
            blocks.append(text)
    for box in answer.get("infoboxes") or []:
        if isinstance(box, dict) and (content := clean(box.get("content"))):
            blocks.append(": ".join(part for part in (clean(box.get("infobox")), content) if part))
    results = [item for item in answer["results"] if isinstance(item, dict) and isinstance(item.get("url"), str) and item["url"]]
    for rank, item in enumerate(results[:limit], 1):
        title, snippet = clean(item.get("title")), clean(item.get("content"))
        lines = [f"{rank}. {title or item['url']}", f"   {item['url']}"]
        if item.get("passages"):
            copy = f", the archive's copy from {item['archived']}" if item.get("archived") else ""
            lines.append(f"   [From the page{copy}:]\n" + item["passages"])
        elif snippet:
            lines.append(f"   {snippet}")
        blocks.append("\n".join(lines))
    if blocks:
        return "\n\n".join(blocks)
    silent = [": ".join(map(str, pair)) for pair in answer.get("unresponsive_engines") or [] if isinstance(pair, list) and pair]
    return f"No results found. Engines that failed: {'; '.join(silent)}" if silent else "No results found"


def results_json(answer):
    """A search answer as the plain JSON the HTTP API and the `sharp` command give."""
    keys = ("passages", "via", "archived")
    return {"results": [dict({"title": r.get("title"), "url": r.get("url"), "snippet": r.get("content") or "",
                              "engines": r.get("engines"), "published": r.get("publishedDate")},
                             **{key: r[key] for key in keys if r.get(key)})
                        for r in answer.get("results", [])],
            "unresponsive_engines": answer.get("unresponsive_engines")}


# MARK: Pages

pages = OrderedDict()
pages_lock = threading.Lock()


FIND_CHARACTERS = 4000


def get_page(address, fresh=False):
    with pages_lock:
        page = None if fresh else pages.get(address)
    if page is None:
        page = read.read(address, fresh=fresh)
        with pages_lock:
            pages[address] = page
            pages.move_to_end(address)
            while len(pages) > KEPT_PAGES:
                pages.popitem(last=False)
    return page


def note(page):
    """A line on where the text came from, when the agent should know: a copy rather than the live page, or a short page."""
    via = page.get("via") or ""
    if via.startswith("archive"):
        return f"[This is the Internet Archive's copy from {page.get('archived')}: the live page refused to load. It may be out of date.]"
    if via.startswith("best effort"):
        return "[Only part of the page could be read; it may need a real browser.]"
    return ""


def page_part(address, offset, find=""):
    page = get_page(address)
    text = page["text"]
    head = (f"# {page['title']}\n" if page.get("title") else "") + f"{page['url']}\n"
    if note(page):
        head += note(page) + "\n"
    if find:
        chosen = passages.select(text, find, budget=FIND_CHARACTERS)
        if chosen:
            return head + f"[Passages about \"{find}\" from a {len(text):,}-character page. Fetch without find for all of it.]\n\n" + chosen
        head += f"[Nothing on the page matched \"{find}\"; here is its start. Try other words, or fetch without find.]\n"
    start = min(max(0, offset), len(text))
    end = min(len(text), start + (FIND_CHARACTERS if find else PAGE_CHARACTERS))
    part = text[start:end] or ("(offset is past the end of the page)" if start > 0 else "(the page has no text)")
    if start == 0:
        part = head + "\n" + part
    if end < len(text):
        part += f"\n\n[Characters {start}-{end} of {len(text)}. Use offset={end} to continue]"
    return part


# MARK: The protocol


def number(value, default):
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else default


def call_tool(name, arguments):
    if name == "search":
        query = arguments.get("query").strip() if isinstance(arguments.get("query"), str) else ""
        if not query:
            raise ToolError("The query is empty")
        limit = max(1, min(number(arguments.get("limit"), DEFAULT_LIMIT), MAX_LIMIT))
        pages = max(0, min(number(arguments.get("read"), settings.get("search_read")), 5))
        find = arguments.get("find").strip() if isinstance(arguments.get("find"), str) else ""
        if not pages:
            return search_text(searxng(query), limit)
        return search_text(search_answer(query, limit, pages, find), limit)
    if name == "fetch":
        address = arguments.get("url").strip() if isinstance(arguments.get("url"), str) else ""
        find = arguments.get("find").strip() if isinstance(arguments.get("find"), str) else ""
        return page_part(address, number(arguments.get("offset"), 0), find)
    raise ToolError(f"Unknown tool: {name}")


def answer(message):
    id = message.get("id")
    if id is None:
        return None
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    method = message.get("method")
    if method == "initialize":
        # Nothing this server uses differs between protocol versions.
        result = {"protocolVersion": params.get("protocolVersion") or "2025-11-25", "capabilities": {"tools": {}},
                  "serverInfo": {"name": "sharp-search", "version": "1.2.1"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            with WORK:
                result = {"content": [{"type": "text", "text": call_tool(params.get("name"), arguments)}]}
        except Exception as error:
            if not isinstance(error, (ToolError, fetch.Unreadable, read.Failed)):
                traceback.print_exc()
            result = {"content": [{"type": "text", "text": str(error) or repr(error)}], "isError": True}
    else:
        return {"jsonrpc": "2.0", "id": id, "error": {"code": -32601, "message": "Method not found"}}
    return {"jsonrpc": "2.0", "id": id, "result": result}


def answer_line(data):
    try:
        message = json.loads(data)
    except ValueError:
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
    if not isinstance(message, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    return answer(message)


# MARK: Transports


def protocol_output():
    """Point fd 1 at stderr, so that SearXNG's output stays out of the protocol stream."""
    out = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)
    return out


def serve_stdio(out):
    lock = threading.Lock()

    def reply(line):
        message = answer_line(line)
        if message is not None:
            with lock:
                out.write(json.dumps(message) + "\n")
                out.flush()

    # At EOF, in-flight calls still finish.
    with ThreadPoolExecutor(max_workers=8) as pool:
        for line in sys.stdin.buffer:
            if line.strip():
                pool.submit(reply, line)


class Server(ThreadingHTTPServer):
    """At most MAX_CLIENTS connections at once (more are closed at once), and an exit when the server's own descriptors
    run near the limit, so a supervisor (launchd, Docker's restart policy) starts a fresh process: a process out of
    descriptors stays up but fails every search and resets every connection. Client connections don't count toward
    that exit, so a peer holding connections open can't trigger it; they are capped and time out when idle instead."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.active = 0
        self.active_lock = threading.Lock()

    def verify_request(self, request, client_address):
        with self.active_lock:
            if self.active >= MAX_CLIENTS:
                return False
            self.active += 1
            clients = self.active
        used, limit = open_files()
        if used is not None and limit > 0 and used - clients > 0.9 * limit:
            print(f"sharp-search-mcp: {used - clients} of {limit} file descriptors held by the server; exiting to be restarted", file=sys.stderr, flush=True)
            os._exit(1)
        return True

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self.active_lock:
                self.active -= 1


class Handler(BaseHTTPRequestHandler):
    """Streamable HTTP without streaming or sessions: each POST gets one JSON response."""

    protocol_version = "HTTP/1.1"
    # A single read that stalls this long closes the connection; REQUEST_SECONDS bounds the whole request.
    timeout = REQUEST_SECONDS

    def handle_one_request(self):
        # Cut the connection if the request isn't all in by the deadline; the handler stops the timer once it has it.
        self.deadline = threading.Timer(REQUEST_SECONDS, self.cut)
        self.deadline.daemon = True
        self.deadline.start()
        try:
            super().handle_one_request()
        finally:
            self.deadline.cancel()

    def cut(self):
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def do_POST(self):
        if not self.allowed():
            return
        length = int(self.headers.get("content-length") or 0)
        if not 0 < length <= MAX_BODY:
            return self.send(400)
        body = self.rfile.read(length)
        self.deadline.cancel()
        message = answer_line(body)
        if message is None:
            return self.send(202)
        self.send(400 if message.get("id") is None else 200, json.dumps(message).encode())

    def do_GET(self):
        self.deadline.cancel()
        path, _, query = self.path.partition("?")
        if path in ("/read", "/search", "/health"):
            if self.allowed(path):
                self.rest(path, urllib.parse.parse_qs(query))
        elif self.allowed():
            self.send(405)

    def do_DELETE(self):
        if self.allowed():
            self.send(405)

    def rest(self, path, query):
        arg = lambda name, default="": (query.get(name) or [default])[0]
        try:
            if path == "/health":
                body = {"ok": True, "open_files": open_files()}
                if metasearch.available():
                    body["search"] = metasearch.health()
            elif path == "/search":
                limit = max(1, min(int(arg("limit", DEFAULT_LIMIT) or DEFAULT_LIMIT), MAX_LIMIT))
                pages = max(0, min(int(arg("read", settings.get("search_read"))), 5))
                with WORK:
                    answer = search_answer(arg("q").strip() or "-", limit, pages, arg("find").strip())
                body = results_json(answer)
            else:
                with WORK:
                    page = get_page(arg("url").strip(), fresh=arg("fresh") == "1")
                text, find = page.get("text") or "", arg("find").strip()
                body = {key: page.get(key) for key in ("url", "title", "via", "archived", "tried")}
                body["chars"] = len(text)
                body["text"] = passages.focus(text, find, int(arg("budget", FIND_CHARACTERS) or FIND_CHARACTERS)) if find else text
        except (ToolError, fetch.Unreadable) as error:
            body = {"error": str(error)}
        except Exception as error:
            traceback.print_exc()
            body = {"error": repr(error)}
        self.send(200, json.dumps(body, ensure_ascii=False).encode())

    def allowed(self, path="/mcp"):
        """Rejects other origins, so that websites can't reach the server through a browser. The Host header must name
        this machine too: a page that rebinds its own domain to 127.0.0.1 sends no Origin on a GET."""
        host = urllib.parse.urlsplit("//" + (self.headers.get("host") or "")).hostname
        if host not in ("localhost", "127.0.0.1", "::1", settings.get("http_host")) or host in ("0.0.0.0", "::"):
            self.send(403)
            return False
        origin = urllib.parse.urlsplit(self.headers.get("origin") or "http://localhost").hostname
        # Clients may add a query string to the URL, such as OpenCode's ?codemode=false.
        if self.path.partition("?")[0] != path:
            self.send(404)
        elif origin not in ("localhost", "127.0.0.1", "::1"):
            self.send(403)
        else:
            return True
        return False

    def send(self, status, body=b""):
        self.send_response(status)
        if body:
            self.send_header("content-type", "application/json")
        if status == 405:
            self.send_header("allow", "POST")
        # A rejected request's body may still be on the connection, where it would be parsed as the start of the next request.
        if status >= 400:
            self.send_header("connection", "close")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def raise_open_files(wanted=4096):
    """Lift the soft limit on open files. SearXNG keeps a connection pool per engine and proxy, each holding a curl multi
    handle (a wakeup pipe) and its sockets, so with a proxy pool the process needs a few hundred descriptors. macOS
    services start with a soft limit of 256; past it, every engine and every new connection fails ("Invalid multi
    handle", "unable to open database file", connection reset)."""
    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = wanted if hard == resource.RLIM_INFINITY else min(wanted, hard)
    if soft != resource.RLIM_INFINITY and soft < target:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        except (ValueError, OSError) as error:
            print(f"sharp-search-mcp: could not raise the open-file limit from {soft}: {error}", file=sys.stderr, flush=True)


def open_files():
    """Descriptors in use and the soft limit, for /health: [used, limit]."""
    import resource

    try:
        used = len(os.listdir("/dev/fd")) - 1  # less the one listdir opened
    except OSError:
        used = None
    return [used, resource.getrlimit(resource.RLIMIT_NOFILE)[0]]


def main():
    options = set(sys.argv[1:])
    if not options <= {"--http", "--no-fallbacks"}:
        sys.exit(__doc__.strip())
    raise_open_files()
    fetch.FALLBACKS = "--no-fallbacks" not in options
    # Docker stops containers with SIGTERM, which PID 1 ignores without a handler.
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    if "--http" in options:
        if not metasearch.available():
            start_engine()
        host, port = settings.get("http_host"), settings.get("http_port")
        print(f"sharp-search-mcp: listening on http://{host}:{port}/mcp", file=sys.stderr, flush=True)
        Server((host, port), Handler).serve_forever()
    else:
        out = protocol_output()
        if not metasearch.available():
            start_engine()
        serve_stdio(out)


if __name__ == "__main__":
    main()
