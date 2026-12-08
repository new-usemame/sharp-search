"""Offline tests of the fork's own logic, where a quiet mistake would cost agents most: a search pool that rests every
engine and returns nothing, and a site adapter that answers with the wrong page."""

import os
import tempfile
import unittest
from unittest import mock

os.environ.update(SHARP_CONFIG=os.devnull, SHARP_CACHE_DIR=tempfile.mkdtemp(), SHARP_ARCHIVE="0")

import json  # noqa: E402
import time  # noqa: E402

import fetch  # noqa: E402
import metasearch  # noqa: E402
import passages  # noqa: E402
import read  # noqa: E402
import server  # noqa: E402
import sites  # noqa: E402


class ExitHealth(unittest.TestCase):
    def test_refused_exit_is_benched_for_that_engine_only(self):
        exits = metasearch.Exits(["http://user:secret@a:1", "http://user:secret@b:2"])
        with mock.patch.object(metasearch.random, "choice", lambda pool: pool[0]):
            first = exits.pick("duckduckgo")
            exits.blame("duckduckgo", 0)
            self.assertNotEqual(exits.pick("duckduckgo"), first, "the refused exit is skipped for that engine")
            self.assertEqual(exits.pick("mojeek"), first, "another engine may still use it")
        self.assertEqual(exits.report()["benched"], {"duckduckgo": ["a:1"]}, "reports never show credentials")

    def test_never_rests_below_two_engines(self):
        exits = metasearch.Exits(["http://a:1"])
        engines = ["duckduckgo", "mojeek", "yandex"]
        for name in ("duckduckgo", "mojeek"):
            for _ in range(metasearch.ENGINE_STRIKES):
                exits.pick(name)
                exits.blame(name, 0)
        self.assertEqual(exits.healthy(engines), engines, "with one engine left, every engine is asked")
        exits.worked("duckduckgo", 0)
        self.assertEqual(exits.healthy(["yandex", "bing"]), ["yandex", "bing"])

    def test_prefers_exits_that_answered(self):
        exits = metasearch.Exits([f"http://e{n}:1" for n in range(30)])
        first = exits.pick("duckduckgo")
        exits.worked("duckduckgo", 0)
        picks = [exits.pick("duckduckgo") for _ in range(200)]
        self.assertGreater(picks.count(first), 100, "most requests go to the exit that answered")
        self.assertGreater(len(set(picks)), 5, "some still explore other exits")

    def test_success_clears_strikes(self):
        exits = metasearch.Exits(["http://a:1"])
        for _ in range(metasearch.ENGINE_STRIKES - 1):
            exits.pick("bing")
            exits.blame("bing", 0)
        exits.worked("bing", 0)
        exits.pick("bing")
        exits.blame("bing", 0)
        self.assertEqual(exits.report()["resting"], [], "only failures in a row rest an engine")


class RedditAdapter(unittest.TestCase):
    URL = "https://www.reddit.com/r/homelab/comments/abc123/my_rack/"

    def answers(self, post):
        def get_json(address, headers=None):
            if "/posts/ids" in address:
                return {"data": [post]}
            if "/comments/tree" in address:
                return {"data": []}
            raise fetch.Unreadable("could not load the page: HTTP 403", 403)

        return mock.patch.object(sites, "get_json", get_json)

    def test_wrong_subreddit_is_refused(self):
        with self.answers({"id": "abc123", "subreddit": "pics", "title": "Something else", "author": "x"}):
            with self.assertRaisesRegex(fetch.Unreadable, "is in r/pics, not r/homelab"):
                sites.reddit(self.URL)

    def test_archive_copy_is_labelled(self):
        with self.answers({"id": "abc123", "subreddit": "HomeLab", "title": "My rack", "author": "x", "selftext": "Ten U."}):
            page = sites.reddit(self.URL)
        self.assertEqual(page["title"], "My rack")
        self.assertTrue(page["text"].startswith("[From the Arctic Shift archive"), page["text"][:60])
        self.assertIn("Ten U.", page["text"])


class SearchWithPages(unittest.TestCase):
    def test_slow_or_failed_pages_keep_their_snippets(self):
        found = {"results": [{"url": f"https://{name}.example/", "title": name, "content": f"{name} snippet"}
                             for name in ("fast", "slow", "broken")], "unresponsive_engines": []}

        def load(url, **options):
            if "slow" in url:
                time.sleep(2)
            if "broken" in url:
                raise fetch.Unreadable("could not load the page: HTTP 403", 403)
            return {"url": url, "text": "Intro.\n\nThe kettle boils in ninety seconds at full power.", "via": "direct"}

        with mock.patch.object(server, "searxng", lambda query: json.dumps(found).encode()), \
                mock.patch.object(read, "read", load), mock.patch.object(server, "READ_WAIT", 0.3):
            started = time.monotonic()
            answer = server.search_answer("kettle boils seconds", 8, 3)
            took = time.monotonic() - started
        self.assertLess(took, 1.5, "a slow page doesn't hold up the answer")
        fast, slow, broken = answer["results"]
        self.assertIn("ninety seconds", fast["passages"])
        self.assertNotIn("passages", slow)
        self.assertNotIn("passages", broken)
        text = server.search_text(answer, 8)
        self.assertIn("slow snippet", text)
        self.assertIn("[From the page:]", text)


class CacheFailsSoft(unittest.TestCase):
    def test_unwritable_cache_never_fails_a_read(self):
        import cache

        with mock.patch.object(cache, "_db", None), mock.patch.dict(os.environ, {"SHARP_CACHE_DIR": "/proc/none/x"}), \
                mock.patch.object(cache.settings, "get", lambda key: "/dev/null/cache" if key == "cache_dir" else 0):
            self.assertIsNone(cache.get("https://a.example/"))
            cache.put("https://a.example/", {"text": "x"})


class Focus(unittest.TestCase):
    def test_no_match_stays_within_budget(self):
        page = "Unrelated words here.\n\n" * 2000
        out = passages.focus(page, "kettle", 500)
        self.assertLess(len(out), 650)
        self.assertIn("No passage matched", out)

    def test_plural_matches_singular(self):
        self.assertIn("ends well", passages.select("Intro text.\n\n## Conclusions\nIt ends well.", "conclusion"))


class Boundaries(unittest.TestCase):
    def test_private_address_never_reaches_a_route(self):
        called = []
        routes = {name: (lambda *a, name=name, **k: called.append(name)) for name in ("render", "browser", "archive", "direct")}
        with mock.patch.multiple(read, **routes):
            for url in ("http://127.0.0.1:8080/", "http://10.1.2.3/admin", "file:///etc/passwd", "-o http://x/"):
                with self.assertRaises(read.Failed, msg=url):
                    read.read(url, fresh=True)
        self.assertEqual(called, [], "no route, including the browser, sees a refused address")

    def test_proxy_never_resolves_a_plain_http_name(self):
        session = fetch.session_for(proxy="http://user:pass@proxy.invalid:1")
        with self.assertRaisesRegex(fetch.Unreadable, "plain http"):
            fetch.pin(session, "http://1.1.1.1/")
        fetch.pin(session, "https://1.1.1.1/")
        self.assertIn(fetch.CurlOpt.CONNECT_TO, session.curl_options, "https through a proxy goes to the checked IP")

    def test_foreign_host_header_is_refused(self):
        answers = []
        handler = server.Handler.__new__(server.Handler)
        handler.send = lambda status, *rest: answers.append(status)
        handler.path = "/read?url=x"
        for host, wanted in (("127.0.0.1:8080", True), ("localhost:8080", True), ("rebound.example:8080", False), ("", False)):
            handler.headers = {"host": host}
            self.assertEqual(bool(handler.allowed("/read")), wanted, host)
        self.assertEqual(answers, [403, 403])


if __name__ == "__main__":
    unittest.main()
