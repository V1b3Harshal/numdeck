#!/usr/bin/env python3
"""
NumDeck - public number and SMS radar.

Polls the public endpoints used by the Temp Number Android app, stores every
number and SMS in SQLite, and serves a localhost dashboard plus JSON/CSV API.

Upstream endpoints (no account required):
  GET https://sever2.tempxapi.com/api/v1/public-numbers
  GET https://sever2.tempxapi.com/api/v1/public-numbers/{id}/messages
  GET https://sever2.tempxapi.com/api/v1/countries

The upstream rate limit is 60 requests/minute. One global limiter keeps every
polling thread and on-demand refresh below that cap.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import queue
import re
import signal
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_NAME = "NumDeck"
VERSION = "1.0.0"
STARTED_AT = time.time()

BASE_URL = "https://sever2.tempxapi.com"
USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)
PER_PAGE = 100
MIN_REQUEST_INTERVAL = 1.10  # ~54 req/min, under the 60/min upstream cap
LIST_INCREMENTAL_INTERVAL = 20.0
LIST_FULL_INTERVAL = 600.0
NEWEST_MESSAGE_INTERVAL = 120.0
NEWEST_MESSAGE_COUNT = 30
BACKFILL_INTERVAL = 4.0
MAX_MESSAGE_QUEUE = 2000
MAX_JSON_BODY = 64 * 1024
MAX_EXPORT_ROWS = 50000
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(SCRIPT_DIR, "static")

# Verification-code patterns. Prefer an alphanumeric or numeric token shortly
# after a keyword such as code/OTP/verification, then fall back to the first
# standalone 4-8 digit group in the body.
_KEYWORD_RE = re.compile(
    r"(?i)(?:code|otp|pin|passcode|verification|verify|auth(?:entication)?|"
    r"security|confirm(?:ation)?|log[\s-]?in)"
)
_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z0-9]{4,8})(?![A-Za-z0-9])")
_EMBEDDED_DIGITS_RE = re.compile(r"(?<!\d)(\d{4,8})(?!\d)")
_PREFIXED_DIGITS_RE = re.compile(r"^[A-Za-z]+(\d{4,8})$")


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _code_in_window(window: str) -> str:
    for match in _TOKEN_RE.finditer(window):
        token = match.group(1)
        if not any(ch.isdigit() for ch in token):
            continue
        prefixed = _PREFIXED_DIGITS_RE.match(token)
        if prefixed:
            return prefixed.group(1)
        return token.upper()
    embedded = _EMBEDDED_DIGITS_RE.search(window)
    return embedded.group(1) if embedded else ""


def extract_code(body: str | None) -> str:
    if not body:
        return ""
    for match in _KEYWORD_RE.finditer(body):
        window = body[match.end():match.end() + 36]
        code = _code_in_window(window)
        if code:
            return code
    match = _EMBEDDED_DIGITS_RE.search(body)
    return match.group(1) if match else ""


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


SCHEMA = """
CREATE TABLE IF NOT EXISTS numbers (
    id INTEGER PRIMARY KEY,
    phone_number TEXT NOT NULL,
    country_code TEXT,
    country_name TEXT,
    country_flag TEXT,
    status TEXT,
    is_new INTEGER NOT NULL DEFAULT 0,
    messages_count INTEGER NOT NULL DEFAULT 0,
    released_at TEXT,
    release_origin TEXT,
    listed_at TEXT,
    first_seen_at TEXT,
    last_seen_at TEXT,
    last_message_at TEXT,
    last_message_from TEXT,
    last_message_body TEXT,
    last_message_code TEXT NOT NULL DEFAULT '',
    messages_synced_at TEXT
);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    number_id INTEGER NOT NULL,
    from_number TEXT,
    to_number TEXT,
    body TEXT,
    code TEXT NOT NULL DEFAULT '',
    received_at TEXT,
    channel TEXT,
    fetched_at TEXT
);

CREATE TABLE IF NOT EXISTS countries (
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    flag TEXT,
    trending INTEGER NOT NULL DEFAULT 0,
    needs_registration INTEGER NOT NULL DEFAULT 0,
    public_numbers_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT,
    PRIMARY KEY (code, name)
);

CREATE TABLE IF NOT EXISTS watchlist (
    number_id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    last_seen_at TEXT
);

CREATE TABLE IF NOT EXISTS watch_unread (
    message_id TEXT PRIMARY KEY,
    number_id INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE INDEX IF NOT EXISTS idx_numbers_country
    ON numbers(country_code, country_name);
CREATE INDEX IF NOT EXISTS idx_numbers_listed
    ON numbers(listed_at DESC);
CREATE INDEX IF NOT EXISTS idx_numbers_last_message
    ON numbers(last_message_at DESC);
CREATE INDEX IF NOT EXISTS idx_numbers_messages_count
    ON numbers(messages_count DESC);
CREATE INDEX IF NOT EXISTS idx_numbers_status
    ON numbers(status);
CREATE INDEX IF NOT EXISTS idx_messages_number_time
    ON messages(number_id, received_at DESC);
CREATE INDEX IF NOT EXISTS idx_messages_received
    ON messages(received_at DESC);
CREATE INDEX IF NOT EXISTS idx_watch_unread_number
    ON watch_unread(number_id);
"""


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    if column not in _column_names(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def init_db(db_path: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        _ensure_column(conn, "messages", "code", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "numbers", "last_message_code", "TEXT NOT NULL DEFAULT ''")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_code ON messages(code)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_numbers_last_code ON numbers(last_message_code)"
        )
        _backfill_codes(conn)
        conn.commit()
    finally:
        conn.close()


def _backfill_codes(conn: sqlite3.Connection) -> None:
    updates = []
    for row in conn.execute(
        "SELECT id, body FROM messages "
        "WHERE (code IS NULL OR code = '') AND body IS NOT NULL AND body <> ''"
    ):
        code = extract_code(row["body"])
        if code:
            updates.append((code, row["id"]))
    if updates:
        conn.executemany("UPDATE messages SET code = ? WHERE id = ?", updates)

    updates = []
    for row in conn.execute(
        "SELECT id, last_message_body FROM numbers "
        "WHERE (last_message_code IS NULL OR last_message_code = '') "
        "AND last_message_body IS NOT NULL AND last_message_body <> ''"
    ):
        code = extract_code(row["last_message_body"])
        if code:
            updates.append((code, row["id"]))
    if updates:
        conn.executemany(
            "UPDATE numbers SET last_message_code = ? WHERE id = ?", updates
        )


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def get_meta(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


class RateLimiter:
    def __init__(self, min_interval: float) -> None:
        self.min_interval = min_interval
        self.lock = threading.Lock()
        self.next_at = 0.0

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            delay = max(0.0, self.next_at - now)
            self.next_at = max(now, self.next_at) + self.min_interval
        if delay > 0:
            time.sleep(delay)


class ApiClient:
    def __init__(self, limiter: RateLimiter, base_url: str = BASE_URL) -> None:
        self.limiter = limiter
        self.base_url = base_url.rstrip("/")
        self.lock = threading.Lock()
        self.request_count = 0
        self.last_error = ""
        self.last_success_at = ""

    def get(self, path: str, params: dict | None = None) -> dict:
        self.limiter.wait()
        url = self.base_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=25) as resp:
                    raw = resp.read()
                    data = json.loads(raw.decode("utf-8"))
                with self.lock:
                    self.request_count += 1
                    self.last_error = ""
                    self.last_success_at = iso_now()
                return data
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "replace")[:300]
                last_exc = exc
                with self.lock:
                    self.last_error = f"HTTP {exc.code}: {body}"
                if exc.code == 429:
                    time.sleep(60)
                    continue
                if 500 <= exc.code < 600 and attempt < 2:
                    time.sleep(2 ** attempt)
                    continue
                raise
            except Exception as exc:  # noqa: BLE001 - network errors are retried
                last_exc = exc
                with self.lock:
                    self.last_error = repr(exc)
                if attempt < 2:
                    time.sleep(2 ** attempt)
                    continue
                raise
        assert last_exc is not None
        raise last_exc


class EventHub:
    """Fan-out queue for server-sent events."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.clients: set[queue.Queue] = set()
        self.closed = False

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=200)
        with self.lock:
            if self.closed:
                q.put_nowait(None)
            else:
                self.clients.add(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            self.clients.discard(q)

    def publish(self, event: str, data: dict) -> None:
        item = {"event": event, "data": data, "at": iso_now()}
        with self.lock:
            targets = list(self.clients)
        for q in targets:
            try:
                q.put_nowait(item)
            except queue.Full:
                pass

    def close(self) -> None:
        with self.lock:
            self.closed = True
            targets = list(self.clients)
            self.clients.clear()
        for q in targets:
            try:
                q.put_nowait(None)
            except queue.Full:
                pass


def upsert_number(conn: sqlite3.Connection, item: dict) -> tuple[int | None, int, bool]:
    number_id = int(item["id"])
    old = conn.execute(
        "SELECT messages_count FROM numbers WHERE id=?", (number_id,)
    ).fetchone()
    old_count = int(old["messages_count"]) if old else None
    is_new_row = old is None
    new_count = int(item.get("messages_count") or 0)
    now = iso_now()
    conn.execute(
        """
        INSERT INTO numbers (
            id, phone_number, country_code, country_name, country_flag,
            status, is_new, messages_count, released_at, release_origin,
            listed_at, first_seen_at, last_seen_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            phone_number=excluded.phone_number,
            country_code=excluded.country_code,
            country_name=excluded.country_name,
            country_flag=excluded.country_flag,
            status=excluded.status,
            is_new=excluded.is_new,
            messages_count=excluded.messages_count,
            released_at=excluded.released_at,
            release_origin=excluded.release_origin,
            listed_at=excluded.listed_at,
            last_seen_at=excluded.last_seen_at
        """,
        (
            number_id,
            item.get("phone_number") or "",
            item.get("country_code") or "",
            item.get("country_name") or "",
            item.get("country_flag") or "",
            item.get("status") or "",
            1 if item.get("is_new") else 0,
            new_count,
            item.get("released_at") or "",
            item.get("release_origin") or "",
            item.get("listed_at") or "",
            now,
            now,
        ),
    )
    return old_count, new_count, is_new_row


def upsert_messages(
    conn: sqlite3.Connection, number_id: int, messages: list[dict]
) -> dict:
    """Store messages and report which ones were new, plus watched unread."""
    now = iso_now()
    watch_row = conn.execute(
        "SELECT created_at FROM watchlist WHERE number_id=?", (number_id,)
    ).fetchone()
    watch_created = watch_row["created_at"] if watch_row else None
    new_message_ids: list[str] = []
    new_unread = 0
    for msg in messages:
        msg_id = str(msg.get("id") or "")
        if not msg_id:
            continue
        existed = conn.execute(
            "SELECT 1 FROM messages WHERE id=?", (msg_id,)
        ).fetchone()
        body = msg.get("body") or ""
        code = str(msg.get("code") or extract_code(body))
        conn.execute(
            """
            INSERT INTO messages (
                id, number_id, from_number, to_number, body, code,
                received_at, channel, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                from_number=excluded.from_number,
                to_number=excluded.to_number,
                body=excluded.body,
                code=excluded.code,
                received_at=excluded.received_at,
                channel=excluded.channel,
                fetched_at=excluded.fetched_at
            """,
            (
                msg_id,
                number_id,
                msg.get("from_number") or "",
                msg.get("to_number") or "",
                body,
                code,
                msg.get("received_at") or "",
                msg.get("channel") or "",
                now,
            ),
        )
        if existed is None:
            new_message_ids.append(msg_id)
            if watch_created is not None:
                received = str(msg.get("received_at") or "")
                if received and received > watch_created:
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO watch_unread "
                        "(message_id, number_id, created_at) VALUES (?, ?, ?)",
                        (msg_id, number_id, now),
                    )
                    if cur.rowcount:
                        new_unread += 1

    if messages:
        latest = max(messages, key=lambda m: str(m.get("received_at") or ""))
        conn.execute(
            """
            UPDATE numbers
               SET last_message_at=?, last_message_from=?,
                   last_message_body=?, last_message_code=?,
                   messages_synced_at=?
             WHERE id=?
            """,
            (
                latest.get("received_at") or "",
                latest.get("from_number") or "",
                latest.get("body") or "",
                str(latest.get("code") or extract_code(latest.get("body") or "")),
                now,
                number_id,
            ),
        )
    else:
        conn.execute(
            "UPDATE numbers SET messages_synced_at=? WHERE id=?",
            (now, number_id),
        )
    return {
        "new_ids": new_message_ids,
        "new_count": len(new_message_ids),
        "watched_new": new_unread,
    }


class Poller:
    def __init__(self, db_path: str, client: ApiClient, hub: EventHub) -> None:
        self.db_path = db_path
        self.client = client
        self.hub = hub
        self.stop_event = threading.Event()
        self.force_incremental = threading.Event()
        self.queue: queue.PriorityQueue = queue.PriorityQueue()
        self.queued: set[int] = set()
        self.queued_lock = threading.Lock()
        self.seq = 0
        self.seq_lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.state = {
            "running": True,
            "last_list_refresh": "",
            "last_full_refresh": "",
            "last_countries_refresh": "",
            "last_message_fetch": "",
            "full_refresh_running": False,
            "full_refresh_page": 0,
            "full_refresh_last_page": 0,
            "last_error": "",
            "queue_size": 0,
        }
        self.threads: list[threading.Thread] = []

    def start(self) -> None:
        for target in (self.list_loop, self.message_loop):
            thread = threading.Thread(target=target, daemon=True)
            thread.start()
            self.threads.append(thread)

    def stop(self) -> None:
        self.stop_event.set()

    def _next_seq(self) -> int:
        with self.seq_lock:
            self.seq += 1
            return self.seq

    def _set_state(self, **kwargs) -> None:
        with self.state_lock:
            self.state.update(kwargs)

    def get_state(self) -> dict:
        with self.state_lock:
            return dict(self.state)

    def enqueue_messages(self, number_id: int, priority: int = 1) -> bool:
        with self.queued_lock:
            if number_id in self.queued or len(self.queued) >= MAX_MESSAGE_QUEUE:
                return False
            self.queued.add(number_id)
        self.queue.put((priority, self._next_seq(), number_id))
        return True

    def _process_page(
        self, conn: sqlite3.Connection, data: dict, enqueue_new: bool
    ) -> tuple[int, int, list[int]]:
        items = data.get("data") or []
        increased: list[int] = []
        new_rows = 0
        with conn:
            for item in items:
                old_count, new_count, is_new_row = upsert_number(conn, item)
                if is_new_row:
                    new_rows += 1
                    if enqueue_new and new_count > 0:
                        increased.append(int(item["id"]))
                elif old_count is not None and new_count > old_count:
                    increased.append(int(item["id"]))
            set_meta(conn, "last_list_refresh", iso_now())
        for number_id in increased[:200]:
            self.enqueue_messages(number_id, priority=1)
        self._set_state(
            last_list_refresh=iso_now(),
            queue_size=self.queue.qsize(),
        )
        return new_rows, len(items), increased

    def refresh_countries(self, conn: sqlite3.Connection) -> None:
        try:
            data = self.client.get("/api/v1/countries")
        except Exception as exc:  # noqa: BLE001
            self._set_state(last_error=f"countries: {exc!r}")
            return
        items = data.get("data") or []
        now = iso_now()
        with conn:
            for country in items:
                conn.execute(
                    """
                    INSERT INTO countries (
                        code, name, flag, trending, needs_registration,
                        public_numbers_count, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(code, name) DO UPDATE SET
                        flag=excluded.flag,
                        trending=excluded.trending,
                        needs_registration=excluded.needs_registration,
                        public_numbers_count=excluded.public_numbers_count,
                        updated_at=excluded.updated_at
                    """,
                    (
                        country.get("code") or "",
                        country.get("name") or "",
                        country.get("flag") or "",
                        1 if country.get("trending") else 0,
                        1 if country.get("needs_registration") else 0,
                        int(country.get("public_numbers_count") or 0),
                        now,
                    ),
                )
            set_meta(conn, "last_countries_refresh", now)
        self._set_state(last_countries_refresh=now)
        self.hub.publish("countries", {"updated": True})

    def refresh_pages(
        self, conn: sqlite3.Connection, start_page: int, end_page: int,
        enqueue_new: bool = True,
    ) -> int:
        new_total = 0
        for page in range(start_page, end_page + 1):
            if self.stop_event.is_set():
                return new_total
            try:
                data = self.client.get(
                    "/api/v1/public-numbers",
                    {"per_page": PER_PAGE, "page": page},
                )
            except Exception as exc:  # noqa: BLE001
                self._set_state(last_error=f"list page {page}: {exc!r}")
                return new_total
            new_rows, _count, _increased = self._process_page(
                conn, data, enqueue_new=enqueue_new
            )
            new_total += new_rows
            meta = data.get("meta") or {}
            last_page = int(meta.get("last_page") or page)
            if page >= last_page:
                return new_total
        return new_total

    def refresh_full(self, conn: sqlite3.Connection) -> None:
        self._set_state(full_refresh_running=True, full_refresh_page=0)
        try:
            try:
                first = self.client.get(
                    "/api/v1/public-numbers",
                    {"per_page": PER_PAGE, "page": 1},
                )
            except Exception as exc:  # noqa: BLE001
                self._set_state(last_error=f"full refresh page 1: {exc!r}")
                return
            meta = first.get("meta") or {}
            last_page = int(meta.get("last_page") or 1)
            self._set_state(full_refresh_last_page=last_page)
            self._process_page(conn, first, enqueue_new=False)
            self._set_state(full_refresh_page=1)
            for page in range(2, last_page + 1):
                if self.stop_event.is_set():
                    return
                try:
                    data = self.client.get(
                        "/api/v1/public-numbers",
                        {"per_page": PER_PAGE, "page": page},
                    )
                except Exception as exc:  # noqa: BLE001
                    self._set_state(last_error=f"full refresh page {page}: {exc!r}")
                    return
                self._process_page(conn, data, enqueue_new=False)
                self._set_state(full_refresh_page=page)
            now = iso_now()
            with conn:
                set_meta(conn, "last_full_refresh", now)
            self._set_state(last_full_refresh=now)
            self.enqueue_newest(conn, 40)
            self.hub.publish("refresh", {"reason": "full", "at": now})
        finally:
            self._set_state(full_refresh_running=False)

    def enqueue_newest(self, conn: sqlite3.Connection, limit: int) -> int:
        rows = conn.execute(
            "SELECT id FROM numbers WHERE messages_count > 0 "
            "ORDER BY listed_at DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        queued = 0
        for row in rows:
            if self.enqueue_messages(int(row["id"]), priority=2):
                queued += 1
        return queued

    def enqueue_backfill(self, conn: sqlite3.Connection) -> bool:
        row = conn.execute(
            """
            SELECT id FROM numbers
             WHERE messages_synced_at IS NULL AND messages_count > 0
             ORDER BY listed_at DESC, id DESC
             LIMIT 1
            """
        ).fetchone()
        if row:
            return self.enqueue_messages(int(row["id"]), priority=3)
        return False

    def list_loop(self) -> None:
        conn = connect(self.db_path)
        try:
            self.refresh_countries(conn)
            self.refresh_pages(conn, 1, 3, enqueue_new=True)
            self.hub.publish("refresh", {"reason": "list", "at": iso_now()})
            self.refresh_full(conn)
            last_incremental = time.monotonic()
            last_full = time.monotonic()
            last_countries = time.monotonic()
            last_newest = 0.0
            last_backfill = 0.0
            while not self.stop_event.is_set():
                now = time.monotonic()
                if self.force_incremental.is_set():
                    self.force_incremental.clear()
                    self.refresh_pages(conn, 1, 2, enqueue_new=True)
                    last_incremental = time.monotonic()
                    self.hub.publish("refresh", {"reason": "manual", "at": iso_now()})
                if now - last_incremental >= LIST_INCREMENTAL_INTERVAL:
                    self.refresh_pages(conn, 1, 2, enqueue_new=True)
                    last_incremental = time.monotonic()
                    self.hub.publish("refresh", {"reason": "list", "at": iso_now()})
                if now - last_full >= LIST_FULL_INTERVAL:
                    self.refresh_full(conn)
                    last_full = time.monotonic()
                if now - last_countries >= LIST_FULL_INTERVAL:
                    self.refresh_countries(conn)
                    last_countries = time.monotonic()
                if now - last_newest >= NEWEST_MESSAGE_INTERVAL:
                    self.enqueue_newest(conn, NEWEST_MESSAGE_COUNT)
                    last_newest = time.monotonic()
                if now - last_backfill >= BACKFILL_INTERVAL:
                    self.enqueue_backfill(conn)
                    last_backfill = time.monotonic()
                self.stop_event.wait(1.0)
        except Exception as exc:  # noqa: BLE001
            self._set_state(last_error=f"list loop: {exc!r}")
        finally:
            conn.close()

    def _message_event(self, conn: sqlite3.Connection, number_id: int, result: dict) -> None:
        row = conn.execute(
            "SELECT phone_number, country_name, last_message_from, "
            "last_message_body, last_message_code, last_message_at "
            "FROM numbers WHERE id=?",
            (number_id,),
        ).fetchone()
        self.hub.publish(
            "messages",
            {
                "number_id": number_id,
                "new_count": result["new_count"],
                "watched_new": result["watched_new"],
                "phone_number": row["phone_number"] if row else "",
                "country_name": row["country_name"] if row else "",
                "from": row["last_message_from"] if row else "",
                "body": row["last_message_body"] if row else "",
                "code": row["last_message_code"] if row else "",
                "received_at": row["last_message_at"] if row else "",
                "at": iso_now(),
            },
        )

    def message_loop(self) -> None:
        conn = connect(self.db_path)
        try:
            while not self.stop_event.is_set():
                try:
                    _priority, _seq, number_id = self.queue.get(timeout=1.0)
                except queue.Empty:
                    continue
                try:
                    with self.queued_lock:
                        self.queued.discard(number_id)
                    data = self.client.get(
                        f"/api/v1/public-numbers/{number_id}/messages",
                        {"page": 1, "per_page": 100},
                    )
                    messages = data.get("data") or []
                    with conn:
                        result = upsert_messages(conn, number_id, messages)
                        set_meta(conn, "last_message_fetch", iso_now())
                    self._set_state(
                        last_message_fetch=iso_now(),
                        queue_size=self.queue.qsize(),
                    )
                    if result["new_count"] > 0:
                        self._message_event(conn, number_id, result)
                except Exception as exc:  # noqa: BLE001
                    self._set_state(last_error=f"messages {number_id}: {exc!r}")
                finally:
                    self.queue.task_done()
        except Exception as exc:  # noqa: BLE001
            self._set_state(last_error=f"message loop: {exc!r}")
        finally:
            conn.close()

    def fetch_messages_now(
        self, number_id: int, page: int = 1, per_page: int = 100
    ) -> dict:
        data = self.client.get(
            f"/api/v1/public-numbers/{number_id}/messages",
            {"page": page, "per_page": per_page},
        )
        messages = data.get("data") or []
        conn = connect(self.db_path)
        try:
            with conn:
                result = upsert_messages(conn, number_id, messages)
                set_meta(conn, "last_message_fetch", iso_now())
            if result["new_count"] > 0:
                self._message_event(conn, number_id, result)
        finally:
            conn.close()
        self._set_state(last_message_fetch=iso_now())
        return {"result": result, "messages": messages}


# ---------------------------------------------------------------------------
# Query layer
# ---------------------------------------------------------------------------


def is_true(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def int_param(params: dict, name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(params.get(name, default))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def _number_filters(params: dict) -> tuple[str, list, str]:
    where: list[str] = []
    args: list = []
    country_code = (params.get("country_code") or "").strip()
    country_name = (params.get("country_name") or "").strip()
    if country_code:
        where.append("n.country_code = ?")
        args.append(country_code)
    if country_name:
        where.append("n.country_name = ?")
        args.append(country_name)
    q = (params.get("q") or "").strip()[:100]
    if q:
        like = f"%{q}%"
        where.append(
            "(n.phone_number LIKE ? OR n.country_name LIKE ? OR "
            "n.last_message_body LIKE ? OR n.last_message_from LIKE ? OR "
            "n.last_message_code LIKE ? OR EXISTS ("
            "SELECT 1 FROM messages m WHERE m.number_id = n.id AND ("
            "m.body LIKE ? OR m.from_number LIKE ? OR m.code LIKE ?)))"
        )
        args.extend([like, like, like, like, like, like, like, like])
    status = (params.get("status") or "Active").strip()
    if status and status.lower() != "all":
        where.append("n.status = ?")
        args.append(status)
    if is_true(params.get("only_with_sms")):
        where.append("n.messages_count > 0")
    if is_true(params.get("only_new")):
        where.append("n.is_new = 1")
    if is_true(params.get("only_code")):
        where.append("n.last_message_code <> ''")
    if is_true(params.get("has_last_sms")):
        where.append("n.last_message_at IS NOT NULL AND n.last_message_at <> ''")
    if is_true(params.get("watched_only")):
        where.append("w.number_id IS NOT NULL")
    if is_true(params.get("unread_only")):
        where.append("EXISTS (SELECT 1 FROM watch_unread u WHERE u.number_id = n.id)")

    sort = (params.get("sort") or "latest").lower()
    order_by = {
        "latest": "n.listed_at DESC, n.id DESC",
        "released": "n.released_at DESC, n.id DESC",
        "last_sms": "(n.last_message_at IS NULL OR n.last_message_at = '') ASC, "
                    "n.last_message_at DESC, n.listed_at DESC",
        "messages": "n.messages_count DESC, n.listed_at DESC",
        "phone": "n.phone_number ASC",
    }.get(sort, "n.listed_at DESC, n.id DESC")
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    return where_sql, args, order_by


_NUMBER_SELECT = """
    SELECT n.id, n.phone_number, n.country_code, n.country_name, n.country_flag,
           n.status, n.is_new, n.messages_count, n.released_at, n.release_origin,
           n.listed_at, n.first_seen_at, n.last_seen_at, n.last_message_at,
           n.last_message_from, n.last_message_body, n.last_message_code,
           n.messages_synced_at,
           CASE WHEN w.number_id IS NULL THEN 0 ELSE 1 END AS watched,
           (SELECT COUNT(*) FROM watch_unread u WHERE u.number_id = n.id) AS unread
      FROM numbers n
      LEFT JOIN watchlist w ON w.number_id = n.id
"""


def query_numbers(db_path: str, params: dict) -> dict:
    where_sql, args, order_by = _number_filters(params)
    page = int_param(params, "page", 1, 1, 100000)
    per_page = int_param(params, "per_page", 50, 1, 200)
    conn = connect(db_path)
    try:
        total = conn.execute(
            f"SELECT COUNT(*) AS c FROM numbers n "
            f"LEFT JOIN watchlist w ON w.number_id = n.id{where_sql}",
            args,
        ).fetchone()["c"]
        rows = conn.execute(
            f"{_NUMBER_SELECT}{where_sql} ORDER BY {order_by} LIMIT ? OFFSET ?",
            args + [per_page, (page - 1) * per_page],
        ).fetchall()
    finally:
        conn.close()
    items = []
    for row in rows:
        item = dict(row)
        item["is_new"] = bool(item["is_new"])
        item["watched"] = bool(item["watched"])
        item["unread"] = int(item["unread"] or 0)
        items.append(item)
    return {
        "page": page,
        "per_page": per_page,
        "total": int(total),
        "last_page": max(1, (int(total) + per_page - 1) // per_page),
        "items": items,
    }


def export_numbers_csv(db_path: str, params: dict) -> str:
    where_sql, args, order_by = _number_filters(params)
    conn = connect(db_path)
    try:
        rows = conn.execute(
            f"{_NUMBER_SELECT}{where_sql} ORDER BY {order_by} LIMIT ?",
            args + [MAX_EXPORT_ROWS],
        ).fetchall()
    finally:
        conn.close()
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(
        [
            "id", "phone_number", "country_code", "country_name", "status",
            "is_new", "messages_count", "listed_at", "released_at",
            "last_message_at", "last_message_from", "last_message_body",
            "last_message_code",
        ]
    )
    for row in rows:
        writer.writerow(
            [
                row["id"], row["phone_number"], row["country_code"],
                row["country_name"], row["status"], int(bool(row["is_new"])),
                row["messages_count"], row["listed_at"], row["released_at"],
                row["last_message_at"], row["last_message_from"],
                row["last_message_body"], row["last_message_code"],
            ]
        )
    return out.getvalue()


def query_countries(db_path: str) -> list[dict]:
    conn = connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT c.code, c.name, c.flag, c.trending, c.needs_registration,
                   c.public_numbers_count,
                   (SELECT COUNT(*) FROM numbers n
                     WHERE n.country_code = c.code
                       AND n.country_name = c.name
                       AND n.status = 'Active') AS active_count,
                   (SELECT COUNT(*) FROM numbers n
                     WHERE n.country_code = c.code
                       AND n.country_name = c.name) AS local_count
              FROM countries c
             WHERE c.public_numbers_count > 0
                OR EXISTS (SELECT 1 FROM numbers n
                            WHERE n.country_code = c.code
                              AND n.country_name = c.name)
             ORDER BY c.trending DESC, c.public_numbers_count DESC, c.name ASC
            """
        ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


def get_number(db_path: str, number_id: int) -> dict | None:
    conn = connect(db_path)
    try:
        row = conn.execute(
            f"{_NUMBER_SELECT} WHERE n.id = ?", (number_id,)
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    item = dict(row)
    item["is_new"] = bool(item["is_new"])
    item["watched"] = bool(item["watched"])
    item["unread"] = int(item["unread"] or 0)
    return item


def query_messages(
    db_path: str, number_id: int, page: int, per_page: int
) -> dict:
    conn = connect(db_path)
    try:
        total = conn.execute(
            "SELECT COUNT(*) AS c FROM messages WHERE number_id=?", (number_id,)
        ).fetchone()["c"]
        rows = conn.execute(
            """
            SELECT id, from_number, to_number, body, code, received_at, channel
              FROM messages
             WHERE number_id=?
             ORDER BY received_at DESC, id DESC
             LIMIT ? OFFSET ?
            """,
            (number_id, per_page, (page - 1) * per_page),
        ).fetchall()
    finally:
        conn.close()
    number = get_number(db_path, number_id)
    return {
        "number": number,
        "page": page,
        "per_page": per_page,
        "total": int(total),
        "last_page": max(1, (int(total) + per_page - 1) // per_page),
        "items": [dict(row) for row in rows],
    }


def export_messages_csv(db_path: str, number_id: int) -> str:
    conn = connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT id, from_number, to_number, body, code, received_at, channel
              FROM messages WHERE number_id=?
             ORDER BY received_at DESC, id DESC
            """,
            (number_id,),
        ).fetchall()
    finally:
        conn.close()
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(
        ["id", "from_number", "to_number", "body", "code", "received_at", "channel"]
    )
    for row in rows:
        writer.writerow(
            [
                row["id"], row["from_number"], row["to_number"], row["body"],
                row["code"], row["received_at"], row["channel"],
            ]
        )
    return out.getvalue()


def query_recent_messages(db_path: str, limit: int, has_code: bool) -> list[dict]:
    conn = connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT m.id, m.number_id, m.from_number, m.to_number, m.body,
                   m.code, m.received_at, m.channel,
                   n.phone_number, n.country_name, n.country_code,
                   n.country_flag
              FROM messages m
              JOIN numbers n ON n.id = m.number_id
             WHERE (? = 0 OR m.code <> '')
             ORDER BY m.received_at DESC, m.id DESC
             LIMIT ?
            """,
            (1 if has_code else 0, limit),
        ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


def query_stats(db_path: str, poller: Poller, client: ApiClient) -> dict:
    now = datetime.now(timezone.utc)
    day_ago = (now - timedelta(hours=24)).isoformat(timespec="seconds")
    conn = connect(db_path)
    try:
        numbers = conn.execute("SELECT COUNT(*) AS c FROM numbers").fetchone()["c"]
        active_numbers = conn.execute(
            "SELECT COUNT(*) AS c FROM numbers WHERE status = 'Active'"
        ).fetchone()["c"]
        messages = conn.execute("SELECT COUNT(*) AS c FROM messages").fetchone()["c"]
        countries = conn.execute(
            "SELECT COUNT(*) AS c FROM countries WHERE public_numbers_count > 0"
        ).fetchone()["c"]
        synced = conn.execute(
            "SELECT COUNT(*) AS c FROM numbers WHERE messages_synced_at IS NOT NULL"
        ).fetchone()["c"]
        added_24h = conn.execute(
            "SELECT COUNT(*) AS c FROM numbers WHERE first_seen_at >= ?", (day_ago,)
        ).fetchone()["c"]
        new_flagged = conn.execute(
            "SELECT COUNT(*) AS c FROM numbers WHERE is_new = 1"
        ).fetchone()["c"]
        messages_24h = conn.execute(
            "SELECT COUNT(*) AS c FROM messages WHERE received_at >= ?", (day_ago,)
        ).fetchone()["c"]
        codes = conn.execute(
            "SELECT COUNT(*) AS c FROM messages WHERE code <> ''"
        ).fetchone()["c"]
        watched = conn.execute(
            "SELECT COUNT(*) AS c FROM watchlist"
        ).fetchone()["c"]
        unread = conn.execute(
            "SELECT COUNT(*) AS c FROM watch_unread"
        ).fetchone()["c"]
        top_countries = [
            dict(row)
            for row in conn.execute(
                """
                SELECT country_code, country_name, country_flag,
                       COUNT(*) AS numbers_count,
                       SUM(messages_count) AS messages_count
                  FROM numbers
                 WHERE country_name <> ''
                 GROUP BY country_code, country_name
                 ORDER BY numbers_count DESC, country_name ASC
                 LIMIT 8
                """
            ).fetchall()
        ]
        meta = {
            row["key"]: row["value"]
            for row in conn.execute("SELECT key, value FROM meta").fetchall()
        }
    finally:
        conn.close()
    state = poller.get_state()
    state.update(
        {
            "app": APP_NAME,
            "version": VERSION,
            "uptime_seconds": int(time.time() - STARTED_AT),
            "numbers": int(numbers),
            "active_numbers": int(active_numbers),
            "messages": int(messages),
            "countries": int(countries),
            "messages_synced_numbers": int(synced),
            "added_24h": int(added_24h),
            "new_flagged": int(new_flagged),
            "messages_24h": int(messages_24h),
            "codes": int(codes),
            "watched": int(watched),
            "unread": int(unread),
            "queue_size": poller.queue.qsize(),
            "request_count": client.request_count,
            "last_api_error": client.last_error,
            "last_api_success_at": client.last_success_at,
            "top_countries": top_countries,
            "meta": meta,
        }
    )
    return state


def watch_add(db_path: str, number_id: int) -> bool:
    conn = connect(db_path)
    try:
        exists = conn.execute(
            "SELECT 1 FROM numbers WHERE id=?", (number_id,)
        ).fetchone()
        if not exists:
            return False
        now = iso_now()
        with conn:
            conn.execute(
                "INSERT INTO watchlist(number_id, created_at, last_seen_at) "
                "VALUES(?, ?, ?) "
                "ON CONFLICT(number_id) DO UPDATE SET last_seen_at=excluded.last_seen_at",
                (number_id, now, now),
            )
            conn.execute("DELETE FROM watch_unread WHERE number_id=?", (number_id,))
    finally:
        conn.close()
    return True


def watch_remove(db_path: str, number_id: int) -> None:
    conn = connect(db_path)
    try:
        with conn:
            conn.execute("DELETE FROM watchlist WHERE number_id=?", (number_id,))
            conn.execute("DELETE FROM watch_unread WHERE number_id=?", (number_id,))
    finally:
        conn.close()


def watch_seen(db_path: str, number_id: int) -> int:
    conn = connect(db_path)
    try:
        with conn:
            cur = conn.execute(
                "DELETE FROM watch_unread WHERE number_id=?", (number_id,)
            )
            conn.execute(
                "UPDATE watchlist SET last_seen_at=? WHERE number_id=?",
                (iso_now(), number_id),
            )
            return cur.rowcount
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    server_version = f"NumDeck/{VERSION}"
    poller: Poller
    client: ApiClient
    hub: EventHub
    db_path: str
    static_dir: str = STATIC_DIR

    def log_message(self, fmt: str, *args) -> None:
        if self.path.startswith("/api/stream"):
            return
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, status: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra:
            for key, value in extra.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data: dict | list, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _error(self, message: str, status: int = 400) -> None:
        self._json({"error": message}, status=status)

    def _read_json(self) -> dict:
        raw_len = self.headers.get("Content-Length") or "0"
        try:
            length = int(raw_len)
        except ValueError:
            raise ValueError("invalid Content-Length")
        if length < 0 or length > MAX_JSON_BODY:
            raise ValueError("request body too large")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("invalid JSON body")
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _serve_static(self, name: str) -> None:
        if not name or "/" in name or "\\" in name or name.startswith("."):
            self._error("not found", status=404)
            return
        full = os.path.normpath(os.path.join(self.static_dir, name))
        if os.path.commonpath([os.path.abspath(self.static_dir), full]) != os.path.abspath(self.static_dir):
            self._error("not found", status=404)
            return
        if not os.path.isfile(full):
            self._error("not found", status=404)
            return
        ext = os.path.splitext(full)[1].lower()
        mime = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".ico": "image/x-icon",
            ".json": "application/json; charset=utf-8",
        }.get(ext, "application/octet-stream")
        with open(full, "rb") as handle:
            body = handle.read()
        self._send(200, body, mime)

    def _stream_events(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        q = self.hub.subscribe()
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    item = q.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                if item is None:
                    break
                payload = (
                    f"event: {item['event']}\n"
                    f"data: {json.dumps(item['data'], ensure_ascii=False)}\n\n"
                ).encode("utf-8")
                self.wfile.write(payload)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            self.hub.unsubscribe(q)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        params = {
            k: v[-1]
            for k, v in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()
        }
        try:
            if path == "/" or path == "/index.html":
                self._serve_static("index.html")
                return
            if path.startswith("/static/"):
                self._serve_static(path[len("/static/"):])
                return
            if path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
                return
            if path == "/healthz":
                self._json({"ok": True, "app": APP_NAME, "version": VERSION})
                return
            if path == "/api/stream":
                self._stream_events()
                return
            if path == "/api/status":
                state = query_stats(self.db_path, self.poller, self.client)
                self._json(state)
                return
            if path == "/api/stats":
                self._json(query_stats(self.db_path, self.poller, self.client))
                return
            if path == "/api/countries":
                self._json({"countries": query_countries(self.db_path)})
                return
            if path == "/api/numbers":
                self._json(query_numbers(self.db_path, params))
                return
            if path == "/api/messages/recent":
                limit = int_param(params, "limit", 8, 1, 100)
                has_code = is_true(params.get("has_code"))
                self._json(
                    {"items": query_recent_messages(self.db_path, limit, has_code)}
                )
                return
            if path == "/api/watchlist":
                filtered = dict(params)
                filtered["watched_only"] = "1"
                self._json(query_numbers(self.db_path, filtered))
                return
            if path == "/api/export/numbers.csv":
                csv_body = export_numbers_csv(self.db_path, params)
                self._send(
                    200,
                    csv_body.encode("utf-8"),
                    "text/csv; charset=utf-8",
                    {"Content-Disposition": 'attachment; filename="numdeck-numbers.csv"'},
                )
                return
            parts = path.strip("/").split("/")
            # /api/numbers/{id}
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "numbers" and parts[2].isdigit():
                number = get_number(self.db_path, int(parts[2]))
                if not number:
                    self._error("number not found", status=404)
                    return
                self._json(number)
                return
            # /api/numbers/{id}/messages
            if (
                len(parts) == 4
                and parts[0] == "api"
                and parts[1] == "numbers"
                and parts[2].isdigit()
                and parts[3] == "messages"
            ):
                number_id = int(parts[2])
                if not get_number(self.db_path, number_id):
                    self._error("number not found", status=404)
                    return
                warning = ""
                if is_true(params.get("refresh")):
                    try:
                        per_page = int_param(params, "per_page", 100, 1, 200)
                        self.poller.fetch_messages_now(number_id, 1, per_page)
                    except Exception as exc:  # noqa: BLE001
                        warning = f"upstream refresh failed: {exc!r}"
                if is_true(params.get("seen")):
                    watch_seen(self.db_path, number_id)
                page = int_param(params, "page", 1, 1, 100000)
                per_page = int_param(params, "per_page", 100, 1, 200)
                result = query_messages(self.db_path, number_id, page, per_page)
                if warning:
                    result["warning"] = warning
                self._json(result)
                return
            # /api/export/numbers/{id}/messages.csv
            if (
                len(parts) == 5
                and parts[0] == "api"
                and parts[1] == "export"
                and parts[2] == "numbers"
                and parts[3].isdigit()
                and parts[4] == "messages.csv"
            ):
                number_id = int(parts[3])
                number = get_number(self.db_path, number_id)
                if not number:
                    self._error("number not found", status=404)
                    return
                csv_body = export_messages_csv(self.db_path, number_id)
                filename = f"numdeck-{number['phone_number'].lstrip('+') or number_id}.csv"
                self._send(
                    200,
                    csv_body.encode("utf-8"),
                    "text/csv; charset=utf-8",
                    {"Content-Disposition": f'attachment; filename="{filename}"'},
                )
                return
            self._error("not found", status=404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            self._error(repr(exc), status=500)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            if path == "/api/refresh":
                self.poller.force_incremental.set()
                self._json({"ok": True})
                return
            parts = path.strip("/").split("/")
            # /api/watchlist/{id}  or /api/watchlist/{id}/seen
            if (
                len(parts) >= 3
                and parts[0] == "api"
                and parts[1] == "watchlist"
                and parts[2].isdigit()
            ):
                number_id = int(parts[2])
                if len(parts) == 3:
                    if not watch_add(self.db_path, number_id):
                        self._error("number not found", status=404)
                        return
                    self.hub.publish("watch", {"number_id": number_id, "watched": True})
                    self._json({"ok": True, "watched": True})
                    return
                if len(parts) == 4 and parts[3] == "seen":
                    cleared = watch_seen(self.db_path, number_id)
                    if cleared:
                        self.hub.publish("watch", {"number_id": number_id, "unread": 0})
                    self._json({"ok": True, "cleared": cleared})
                    return
            self._error("not found", status=404)
        except ValueError as exc:
            self._error(str(exc), status=400)
        except Exception as exc:  # noqa: BLE001
            self._error(repr(exc), status=500)

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            parts = path.strip("/").split("/")
            if (
                len(parts) == 3
                and parts[0] == "api"
                and parts[1] == "watchlist"
                and parts[2].isdigit()
            ):
                number_id = int(parts[2])
                watch_remove(self.db_path, number_id)
                self.hub.publish("watch", {"number_id": number_id, "watched": False})
                self._json({"ok": True, "watched": False})
                return
            self._error("not found", status=404)
        except Exception as exc:  # noqa: BLE001
            self._error(repr(exc), status=500)


class NumDeckServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def build_server(
    host: str, port: int, db_path: str, start_poller: bool = True
) -> tuple[NumDeckServer, Poller, ApiClient, EventHub]:
    init_db(db_path)
    hub = EventHub()
    limiter = RateLimiter(MIN_REQUEST_INTERVAL)
    client = ApiClient(limiter)
    poller = Poller(db_path, client, hub)
    Handler.poller = poller
    Handler.client = client
    Handler.hub = hub
    Handler.db_path = db_path
    Handler.static_dir = STATIC_DIR
    server = NumDeckServer((host, port), Handler)
    if start_poller:
        poller.start()
    return server, poller, client, hub


def main() -> None:
    parser = argparse.ArgumentParser(description=f"{APP_NAME} - public number and SMS radar")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--db",
        default=os.path.join(SCRIPT_DIR, "numdeck.sqlite3"),
    )
    parser.add_argument("--no-poller", action="store_true")
    args = parser.parse_args()

    os.makedirs(os.path.dirname(os.path.abspath(args.db)), exist_ok=True)
    server, poller, _client, hub = build_server(
        args.host, args.port, args.db, start_poller=not args.no_poller
    )
    actual_port = server.server_address[1]
    print(f"{APP_NAME} {VERSION}: http://{args.host}:{actual_port}", flush=True)
    print(f"SQLite: {os.path.abspath(args.db)}", flush=True)
    if not args.no_poller:
        print(
            "Poller running. Full list refresh takes about 2 minutes at the upstream rate limit.",
            flush=True,
        )

    stopping = threading.Event()

    def handle_signal(_signum, _frame) -> None:
        if not stopping.is_set():
            stopping.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        poller.stop()
        hub.close()
        server.server_close()
        print("\nStopping…", flush=True)


if __name__ == "__main__":
    main()
