"""sharp: search the web and read pages from a shell.

  sharp search "query" [-n 8] [--read 3] [--find "what you want to know"] [--json]
  sharp read URL [--find "what you want"] [--budget 4000] [--max 40000] [--json] [--fresh] [--no-browser]

When the HTTP server is running (server.py --http), the command asks it, so every caller shares one cache, one pace per
site and one warm search engine. Otherwise it does the work in this process.
"""

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import settings  # noqa: E402


def server(path, **query):
    """The running server's JSON answer, or None when no server is listening."""
    address = f"http://{settings.get('http_host')}:{settings.get('http_port')}"
    try:
        urllib.request.urlopen(address + "/health", timeout=0.3).read()
    except Exception:
        return None
    with urllib.request.urlopen(f"{address}{path}?{urllib.parse.urlencode(query)}", timeout=150) as answer:
        return json.loads(answer.read())


def search(args):
    pages = settings.get("search_read") if args.read is None else args.read
    answer = server("/search", q=args.query, limit=args.n, read=pages, find=args.find or "")
    if answer is None:
        import logging

        logging.disable(logging.WARNING)
        import server as engine

        try:
            answer = engine.results_json(engine.search_answer(args.query, args.n, pages, args.find or ""))
        except engine.ToolError as error:
            answer = {"error": str(error), "results": []}
    if args.json:
        print(json.dumps(answer, ensure_ascii=False))
        return 0 if answer.get("results") else 1
    if answer.get("error"):
        print(f"sharp: {answer['error']}", file=sys.stderr)
        return 1
    for rank, item in enumerate(answer["results"], 1):
        print(f"{rank}. {item.get('title') or item['url']}\n   {item['url']}")
        if item.get("passages"):
            copy = f", the archive's copy from {item['archived']}" if item.get("archived") else ""
            print(f"   [From the page{copy}:]\n{item['passages']}\n")
        elif item.get("snippet"):
            print("   " + " ".join(item["snippet"].split())[:400])
    if not answer["results"]:
        failed = "; ".join(f"{a}: {b}" for a, b in answer.get("unresponsive_engines") or [])
        print("No results." + (f" Engines that failed: {failed}" if failed else ""), file=sys.stderr)
        return 1
    return 0


def read_page(args):
    answer = None
    if not args.no_browser:
        answer = server("/read", url=args.url, find=args.find or "", budget=args.budget, fresh="1" if args.fresh else "")
    if answer is None:
        import passages
        import read

        try:
            page = read.read(args.url, fresh=args.fresh, use_browser=not args.no_browser)
        except Exception as error:
            answer = {"error": str(error)}
        else:
            text = page.get("text") or ""
            answer = {key: page.get(key) for key in ("url", "title", "via", "archived", "tried")}
            answer["chars"] = len(text)
            answer["text"] = passages.focus(text, args.find, args.budget) if args.find else text
    if answer.get("text") is not None:
        answer["text"] = answer["text"][:args.max]
    if args.json:
        print(json.dumps(answer, ensure_ascii=False))
        return 1 if answer.get("error") else 0
    if answer.get("error"):
        print(f"sharp: could not read {args.url}: {answer['error']}", file=sys.stderr)
        return 1
    head = [answer.get("via") or "", f"{answer['chars']:,} chars"]
    if answer.get("archived"):
        head.append(f"archived copy from {answer['archived']}, the live page refused")
    if args.find:
        head.append(f"passages about \"{args.find}\"")
    elif answer["chars"] > args.max:
        head.append(f"cut at {args.max:,}; --find returns the parts you need")
    print(f"[{' · '.join(part for part in head if part)}]")
    if answer.get("title"):
        print(f"# {answer['title']}")
    print(answer["text"])
    return 0


def main():
    parser = argparse.ArgumentParser(prog="sharp", description="Search the web and read pages.")
    commands = parser.add_subparsers(dest="command", required=True)
    s = commands.add_parser("search", help="search the web")
    s.add_argument("query")
    s.add_argument("-n", type=int, default=8, help="results (default 8)")
    s.add_argument("--read", type=int, help="top results to read for passages (default 3; 0 for snippets only)")
    s.add_argument("--find", help="what you want to know, to pick passages by (default: the query)")
    s.add_argument("--json", action="store_true")
    r = commands.add_parser("read", help="read a page or PDF")
    r.add_argument("url")
    r.add_argument("--find", help="return only the passages about this")
    r.add_argument("--budget", type=int, default=4000, help="characters of passages with --find (default 4000)")
    r.add_argument("--max", type=int, default=40000, help="most characters to print (default 40000)")
    r.add_argument("--json", action="store_true")
    r.add_argument("--fresh", action="store_true", help="skip the cache")
    r.add_argument("--no-browser", action="store_true", help="never hand the page to a real browser")
    args = parser.parse_args()
    return search(args) if args.command == "search" else read_page(args)


if __name__ == "__main__":
    sys.exit(main())
