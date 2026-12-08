"""SearXNG run inside this process, as a library: no second server, no loopback HTTP, about 85 MB.

server.py uses this when the `searx` package can be imported (a native install) and falls back to the SearXNG server
on loopback otherwise (the container). The answer is the JSON SearXNG's own API returns, so the rest of server.py is
the same either way.

With settings.proxies and search_egress "proxy", each engine request leaves from an exit picked at random among those
that engine hasn't been refused from lately. Sites judge each address on its own: on 2026-12-08 DuckDuckGo answered
from most exits and asked for a CAPTCHA from a few, Mojeek refused some, and Yahoo sent empty pages from others. So a
refusal benches that engine-and-exit pair (EXIT_REST seconds) rather than the whole engine, and an engine that failed
is asked once more from another exit while the search still has time. SearXNG's own suspension is turned off for the
same reason (settings.engine_rest, default 0); it suits one fixed address, not a pool.
"""

import json
import os
import random
import threading
import time

import settings

_lock = threading.Lock()
_state = {"ready": False, "error": None, "engines": []}
HERE = os.path.dirname(os.path.abspath(__file__))
EXIT_REST = 1200
# An engine that failed this many searches in a row, each from a different exit, is broken or refusing every address
# (Yahoo's parser on 2026-12-08), not one exit: it sits out ENGINE_REST seconds. One success clears the count. Single
# refusals are common (DuckDuckGo asked one exit in eight for a CAPTCHA), so the bar is several in a row.
ENGINE_STRIKES = 5
ENGINE_REST = 600
# Share of requests sent from an exit the engine answered from lately; the rest try other exits, so the pool's
# picture stays current and no one exit carries all of an engine's traffic.
STICKY = 0.7
# Seconds a search may take, retries included.
BUDGET = 7.0


class Exits:
    """Which exit each engine request leaves from, and which exits an engine was refused from lately."""

    def __init__(self, exits):
        self.exits = list(exits)
        self.benched = {}  # (engine, exit) -> until
        self.last = {}  # engine -> [(time, exit)]
        self.strikes = {}  # engine -> failures in a row
        self.resting = {}  # engine -> until
        self.good = {}  # engine -> {exit: when it last answered}
        self.lock = threading.Lock()

    @staticmethod
    def label(proxy):
        """An exit as it may be shown: host and port, never credentials."""
        return proxy.rsplit("@", 1)[-1]

    def healthy(self, engines):
        """The engines not resting; all of them when fewer than two would be left."""
        now = time.monotonic()
        with self.lock:
            fit = [name for name in engines if self.resting.get(name, 0) < now]
        return fit if len(fit) >= min(2, len(engines)) else list(engines)

    def worked(self, engine, since):
        """`engine` answered a search that started at `since`: the exits it used since then work for it."""
        now = time.monotonic()
        with self.lock:
            self.strikes[engine] = 0
            good = self.good.setdefault(engine, {})
            for at, chosen in self.last.get(engine, []):
                if at >= since:
                    good[chosen] = now

    def pick(self, engine):
        now = time.monotonic()
        with self.lock:
            fit = [e for e in self.exits if self.benched.get((engine, e), 0) < now]
            known = [e for e, at in (self.good.get(engine) or {}).items() if now - at < EXIT_REST and e in fit]
            if known and random.random() < STICKY:
                fit = known
            chosen = random.choice(fit or self.exits)
            self.last.setdefault(engine, []).append((now, chosen))
            self.last[engine] = self.last[engine][-8:]
        return chosen

    def blame(self, engine, since):
        """`engine` failed a search that started at `since`: bench the exits it used since then, and count one strike
        (one per failed search, however many requests the engine made in it)."""
        now = time.monotonic()
        with self.lock:
            for at, chosen in self.last.get(engine, []):
                if at >= since:
                    self.benched[(engine, chosen)] = now + EXIT_REST
                    (self.good.get(engine) or {}).pop(chosen, None)
            self.strikes[engine] = self.strikes.get(engine, 0) + 1
            if self.strikes[engine] >= ENGINE_STRIKES:
                self.resting[engine] = now + ENGINE_REST
                self.strikes[engine] = 0

    def report(self):
        """What is benched, for logs: engine -> exits (host:port) and whether the engine rests."""
        now = time.monotonic()
        with self.lock:
            out = {}
            for (engine, chosen), until in self.benched.items():
                if until > now:
                    out.setdefault(engine, []).append(self.label(chosen))
            return {"benched": out, "resting": [e for e, until in self.resting.items() if until > now]}

    def cycle(self, engine):
        """A stand-in for SearXNG's proxy cycle on one engine's network."""
        while True:
            yield (("all://", self.pick(engine)),)


def _merge(first, second):
    seen = {item["url"] for item in first["results"]}
    first["results"] += [item for item in second["results"] if item["url"] not in seen]
    first["results"].sort(key=lambda item: -(item.get("score") or 0))
    failed = {name for name, _ in second["unresponsive_engines"]}
    first["unresponsive_engines"] = [pair for pair in first["unresponsive_engines"] if pair[0] in failed]
    for key in ("answers", "suggestions", "corrections", "infoboxes"):
        first[key] = first[key] or second[key]
    return first


def health():
    """What the in-process search is using, for /health: engines, how many exits, and which are benched or resting.
    Empty until the first search starts SearXNG. Exits appear as host:port only."""
    if not _state["ready"]:
        return {}
    exits = _state.get("exits")
    out = {"engines": _state["engines"], "exits": len(exits.exits) if exits else 0}
    if exits:
        out.update(exits.report())
    return out


def available():
    try:
        import searx  # noqa: F401
    except ImportError:
        return False
    return True


def _start():
    with _lock:
        if _state["ready"]:
            return
        os.environ.setdefault("SEARXNG_SETTINGS_PATH", os.path.join(HERE, "..", "searxng", "settings.yml"))
        from searx import settings as searx_settings
        import searx.search

        wanted = settings.get("engines")
        chosen = []
        for engine in searx_settings["engines"]:
            if engine["name"] in wanted:
                engine = dict(engine, disabled=False, inactive=False)
                engine.pop("tokens", None)
                chosen.append(engine)
        outgoing = searx_settings["outgoing"]
        outgoing["request_timeout"] = 4.0
        outgoing["max_request_timeout"] = 8.0
        proxies = settings.proxies() if settings.get("search_egress") == "proxy" else []
        for engine in chosen:
            if proxies:
                # Gives each engine its own network, whose proxy cycle is replaced below.
                engine["proxies"] = {"all://": list(proxies)}
        rest = settings.get("engine_rest")
        searx_settings["search"]["suspended_times"] = {
            "SearxEngineAccessDenied": rest, "SearxEngineCaptcha": rest, "SearxEngineTooManyRequests": rest,
            "cf_SearxEngineCaptcha": rest, "cf_SearxEngineAccessDenied": rest, "recaptcha_SearxEngineCaptcha": rest,
        }
        searx_settings["search"]["formats"] = ["json"]
        searx.search.initialize(settings_engines=chosen, check_network=False, enable_metrics=True)
        import searx.engines

        # An engine that needs a key or failed to load isn't in SearXNG's table.
        chosen = [engine for engine in chosen if engine["name"] in searx.engines.engines]
        _state["exits"] = None
        if proxies:
            from searx.network import network as searx_network

            exits = Exits(proxies)
            for engine in chosen:
                searx_network.NETWORKS[engine["name"]]._proxies_cycle = exits.cycle(engine["name"])
            _state["exits"] = exits
        import flask

        # SearXNG's search threads copy the current Flask request context.
        _state["app"] = flask.Flask("sharp-search")
        _state["engines"] = [engine["name"] for engine in chosen]
        _state["ready"] = True


def search(query, language=None):
    """SearXNG's JSON answer for `query`, as bytes."""
    _start()
    started = time.monotonic()
    exits = _state["exits"]
    engines = exits.healthy(_state["engines"]) if exits else _state["engines"]
    answer = _search(query, engines, language, 5.0)
    failed = [name for name, _ in answer["unresponsive_engines"]]
    if exits:
        for name in engines:
            if name not in failed:
                exits.worked(name, started)
    if exits and failed:
        for name in failed:
            exits.blame(name, started)
        failed = [name for name in failed if name in exits.healthy(failed)]
    # Each engine finds pages the others miss (on 2026-12-08 Mojeek alone found the page holding the answer more often
    # than Yandex alone), so a failed engine is asked again from another exit even when the rest returned plenty.
    if exits and failed:
        left = BUDGET - (time.monotonic() - started)
        if left > 1.5:
            again = time.monotonic()
            second = _search(query, failed, language, min(4.0, left))
            failed_again = {name for name, _ in second["unresponsive_engines"]}
            for name in failed:
                if name in failed_again:
                    exits.blame(name, again)
                else:
                    exits.worked(name, again)
            answer = _merge(answer, second)
    from searx.webutils import JSONEncoder

    return json.dumps(answer, cls=JSONEncoder).encode("utf-8")


def _search(query, engines, language, timeout):
    import searx.search
    from searx.search.models import EngineRef, SearchQuery

    language = language or os.environ.get("SHARP_SEARCH_LANGUAGE", "en-US")
    refs = [EngineRef(name, "general") for name in engines]
    query_ = SearchQuery(query, refs, lang=language, safesearch=0, timeout_limit=timeout)
    with _state["app"].test_request_context("/"):
        result = searx.search.Search(query_).search()
        result.close()
        # searx.webutils.get_json_response, without the translated error names that need Flask-Babel.
        return {
            "query": query_.query,
            "results": [item.as_dict() for item in result.get_ordered_results()],
            "answers": [item.as_dict() for item in result.answers],
            "corrections": list(result.corrections),
            "infoboxes": result.infoboxes,
            "suggestions": list(result.suggestions),
            "unresponsive_engines": sorted([item.engine, item.error_type] for item in result.unresponsive_engines),
        }
