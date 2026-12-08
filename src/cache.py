"""A small shared page cache in SQLite, so a page one agent read a minute ago costs the next agent nothing, and a page
that just failed isn't retried by every caller at once."""

import json
import os
import sqlite3
import threading
import time

import settings

_lock = threading.Lock()
_db = None


def _connect():
    global _db
    if _db is None:
        os.makedirs(settings.get("cache_dir"), exist_ok=True)
        _db = sqlite3.connect(os.path.join(settings.get("cache_dir"), "pages.sqlite"), check_same_thread=False, timeout=10)
        _db.execute("pragma journal_mode=wal")
        _db.execute("create table if not exists pages (url text primary key, at real, ok integer, page text)")
    return _db


def get(url):
    """The cached page for `url` as (page, ok), or None when there is no fresh entry."""
    with _lock:
        try:
            row = _connect().execute("select at, ok, page from pages where url = ?", (url,)).fetchone()
        except (sqlite3.Error, OSError):
            return None
    if not row:
        return None
    at, ok, page = row
    if time.time() - at > (settings.get("cache_ttl") if ok else settings.get("fail_ttl")):
        return None
    return json.loads(page), bool(ok)


def put(url, page, ok=True):
    with _lock:
        try:
            db = _connect()
            db.execute("insert or replace into pages values (?, ?, ?, ?)", (url, time.time(), int(ok), json.dumps(page)))
            db.commit()
            if os.urandom(1)[0] < 2:
                db.execute("delete from pages where at < ?", (time.time() - 7 * 86400,))
                db.commit()
        except (sqlite3.Error, OSError):
            pass  # A cache that can't be written (a read-only home in a container) must never fail the read.
