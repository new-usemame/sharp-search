<p align="center"><img src="docs/banner.svg" alt="sharp-search. Passes bot checks. No browser."></p>

<p align="center"><a href="#install">Install</a> / <a href="#comparison">Comparison</a> / <a href="#how-it-works">How it works</a></p>

A minimal, fast and light MCP server that:

- Searches the web and fetches pages
- Passes bot checks
- Needs no browser and no API keys

## This fork

Upstream's two tools, made to answer more of what agents ask in fewer tokens. Everything below is optional: with no
settings, the fork behaves as upstream does.

- **search reads the top pages.** Each result carries the passages of its page that match the query (or `find`),
  read in parallel and cut to about 1,500 characters a page, so the answer is usually in the search result. On 45
  real research questions, the passages held 0.76 of the answer facts against 0.55 for snippets alone, at a median
  2.8 s. `read: 0` gives upstream's snippets.
- **fetch climbs a ladder** and stops at the first rung that returns the page's text: a cache; a site's own clean
  source (GitHub, Stack Exchange, Hacker News, X, Apple docs, Discourse, Reddit's archive, PubMed, YouTube, Shopify);
  Safari's, then Chrome's and Firefox's fingerprint; two proxy exits; [Lightpanda](https://github.com/lightpanda-io/browser)
  for pages built by scripts; the Wayback Machine's copy, labelled with its date; and a real browser through a command
  you provide. PDFs are read with pypdfium2. Each page says which rung read it. `find` returns passages, not the page.
- **Search engines through a proxy pool.** With `proxies` set, each engine request leaves from an exit that engine
  hasn't been refused from lately; a refusal benches that engine-and-exit pair, not the engine, and a failed engine is
  asked once more from another exit.
- **Polite by default.** One request at a time per host, a second apart, and repeat reads come from the cache.
- **Native, no Docker.** SearXNG runs inside the server process as a library (about 85 MB).
- **`sharp` command** for scripts: `sharp search "query" [--read 3] [--find "..."]`, `sharp read URL [--find "..."]`.
  It uses a running HTTP server when there is one, otherwise works in-process.

Native install (macOS or Linux, Python 3.11+):

```sh
V=~/.local/share/sharp-search
python3 -m venv $V/venv
git clone https://github.com/searxng/searxng $V/searxng && git -C $V/searxng checkout a7163d091   # the image's SearXNG
$V/venv/bin/pip install -r $V/searxng/requirements.txt curl_cffi lxml pypdfium2
echo $V/searxng > "$($V/venv/bin/python -c 'import site; print(site.getsitepackages()[0])')/searxng.pth"
$V/venv/bin/python src/server.py --http      # or without --http for stdio
```

Settings live in `~/.config/sharp-search/config.toml` (or `$SHARP_CONFIG`); each key can also be set as `SHARP_<KEY>`.
The keys and what each does are in [src/settings.py](src/settings.py): `proxies` or `proxy_command`, `engines`,
`lightpanda`, `browser_command`, `search_read`, `cache_ttl`, `host_interval`, `http_port`.

The HTTP server has no login: anyone who can reach its port can search and read pages through it. Natively it listens
on 127.0.0.1 only. The image listens on every interface inside the container (a published port can't reach the
container's own loopback), so publish it on your machine's loopback only:
`docker run -d --rm -p 127.0.0.1:8080:8080 ghcr.io/belluxx/sharp-search-mcp --http`, then use
`http://127.0.0.1:8080/mcp`. A plain `-p 8080:8080` would open it to your whole network.

## Comparison

<picture>
  <source media="(max-width: 767px)" srcset="docs/bench-stacked.svg">
  <img src="docs/bench.svg" width="100%" alt="Bot-protected pages fetched, out of 64: Exa 69%, sharp-search 66%, Scrapling stealth 48%, mcp-searxng 38%, Scrapling HTTP 33%, wigolo 31%, DuckDuckGo MCP 23%, Fetch MCP 16%, open-webSearch 13%, Claude Code 13%, Playwright MCP 9%. Peak memory: Fetch MCP 94 MB, DuckDuckGo MCP 94 MB, open-webSearch 176 MB, sharp-search 235 MB, Scrapling HTTP 240 MB, Playwright MCP 773 MB, Scrapling stealth 1,226 MB, mcp-searxng 1,243 MB, wigolo 2,682 MB. Tool definition size in characters: sharp-search 974, Fetch MCP 1,161, Claude Code 2,024, Exa 2,430, open-webSearch 2,792, DuckDuckGo MCP 3,161, mcp-searxng 7,602, Playwright MCP 22,260, wigolo 36,043, Scrapling 49,861.">
</picture>

<details>
<summary>All results</summary>

| Server | Pages fetched | Search hits | Median fetch | Median search | Peak memory | Image | Tool definitions |
|---|--:|--:|--:|--:|--:|--:|--:|
| Exa <sub>hosted</sub> | 44/64 (69%) | 29/30 | 0.52 s | 0.70 s | – | – | 2,430 (2 tools) |
| **sharp-search** | **42/64 (66%)** | **30/30** | **0.95 s** | **0.92 s** | **235 MB** | **376 MB** | **974 (2 tools)** |
| Scrapling stealth <sub>headless browser</sub> | 31/64 (48%) | – | 6.68 s | – | 1,226 MB | 1,583 MB | 49,861 (17 tools) |
| mcp-searxng <sub>with FlareSolverr, headless browser</sub> | 24/64 (38%) | 29/30 | 2.42 s | 0.42 s | 1,243 MB | 1,218 MB | 7,602 (4 tools) |
| Scrapling HTTP | 21/64 (33%) | – | 0.34 s | – | 240 MB | 1,583 MB | 49,861 (17 tools) |
| wigolo <sub>headless browser</sub> | 20/64 (31%) | 7/30 | 3.67 s | 2.82 s | 2,682 MB | 2,242 MB | 36,043 (10 tools) |
| DuckDuckGo MCP | 15/64 (23%) | 0/30 | 0.22 s | 1.10 s | 94 MB | 193 MB | 3,161 (2 tools) |
| Fetch MCP | 10/64 (16%) | – | 0.48 s | – | 94 MB | 295 MB | 1,161 (1 tool) |
| open-webSearch | 8/64 (13%) | 26/30 | 0.45 s | 1.95 s | 176 MB | 598 MB | 2,792 (6 tools) |
| Claude Code <sub>built-in WebSearch and WebFetch</sub> | 8/64 (13%) | 24/30 | 2.18 s | 5.49 s | – | – | 2,024 (2 tools) |
| Playwright MCP <sub>headless browser</sub> | 6/64 (9%) | – | 0.82 s | – | 773 MB | 1,135 MB | 22,260 (25 tools) |

Search hits: queries, out of 30, with the expected page in the top 5 results.

</details>

## Install

Pull the image first (so the client doesn't time out on the first start while it downloads):

```sh
docker pull ghcr.io/belluxx/sharp-search-mcp
```

Claude Code:

```sh
claude mcp add -s user sharp-search -- docker run -i --rm --pull=always ghcr.io/belluxx/sharp-search-mcp
```

Codex:

```sh
codex mcp add sharp-search -- docker run -i --rm --pull=always ghcr.io/belluxx/sharp-search-mcp
```

Pi:

```sh
pi mcp add sharp-search --exposure direct -- docker run -i --rm --pull=always ghcr.io/belluxx/sharp-search-mcp
```

For Cursor and VS Code, in one click: [![Install in Cursor](https://cursor.com/deeplink/mcp-install-dark.svg)](https://cursor.com/install-mcp?name=sharp-search&config=eyJjb21tYW5kIjoiZG9ja2VyIiwiYXJncyI6WyJydW4iLCItaSIsIi0tcm0iLCItLXB1bGw9YWx3YXlzIiwiZ2hjci5pby9iZWxsdXh4L3NoYXJwLXNlYXJjaC1tY3AiXX0=) [![Install in VS Code](https://img.shields.io/badge/VS_Code-Install_Server-0098FF?style=flat-square&logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect/mcp/install?name=sharp-search&config=%7B%22command%22%3A%22docker%22%2C%22args%22%3A%5B%22run%22%2C%22-i%22%2C%22--rm%22%2C%22--pull%3Dalways%22%2C%22ghcr.io%2Fbelluxx%2Fsharp-search-mcp%22%5D%7D)

## How it works

![The agent calls server.py over MCP. search goes through SearXNG to search engines; fetch goes through fetch.py to websites, with bot checks solved in a Deno sandbox.](docs/how-it-works.svg)

- **search** asks a SearXNG instance inside the container, which queries several search engines at once and merges their results
- **fetch** requests the page with Safari's TLS fingerprint and returns it as Markdown
- **Bot checks**: challenge scripts run offline in happy-dom, sandboxed

## Blocked pages

A fetch sends requests as Safari. If a site blocks it, it is fetched again as the link previews
of Slack and iMessage. To skip those retries, add `--no-fallbacks`:

```sh
docker run -i --rm --pull=always ghcr.io/belluxx/sharp-search-mcp --no-fallbacks
```

## Security stuff

- fetch only connects to public IPs, including after redirects, so it can't reach localhost or your
  LAN.
- Bot-check scripts run in [happy-dom](https://github.com/capricorn86/happy-dom), inside a Deno
  sandbox with no file, process or network access + a time and memory limit.

For extra hardening:

```sh
docker run -i --rm --pull=always --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges --memory 512m ghcr.io/belluxx/sharp-search-mcp
```
