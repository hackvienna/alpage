"""Durable canon, lessons, leases, and reputation behind the ghost board.

The live map stays in memory and is still rebuilt by replaying ideas.
This file is the part a restart must not throw away, and the part a JSON
list of raw idea text cannot hold: who decided, why, and who is writing.
"""

from __future__ import annotations

import os
import sqlite3

LEASE_SECONDS = 30 * 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS ideas (
    id INTEGER PRIMARY KEY,
    seat TEXT NOT NULL,
    text TEXT NOT NULL,
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS canon (
    text TEXT PRIMARY KEY,
    decided_by TEXT NOT NULL,
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS lessons (
    id INTEGER PRIMARY KEY,
    text TEXT NOT NULL,
    reason TEXT NOT NULL,
    seat TEXT NOT NULL,
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS leases (
    area TEXT PRIMARY KEY,
    seat TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS reputation (
    seat TEXT PRIMARY KEY,
    successes INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0
);
"""


class Memory:
    def __init__(self, path: str) -> None:
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(
            path, isolation_level=None, timeout=10, check_same_thread=False
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    def replace_ideas(self, rows: list[dict]) -> None:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute("DELETE FROM ideas")
            self.conn.executemany(
                "INSERT INTO ideas(seat, text, at) VALUES (?, ?, ?)",
                [(r["seat"], r["text"], r["at"]) for r in rows],
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def ideas(self) -> list[dict]:
        return [
            dict(row)
            for row in self.conn.execute("SELECT seat, text, at FROM ideas ORDER BY id")
        ]

    def meta_get(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def meta_set(self, key: str, value: str) -> None:
        self.conn.execute(
            """
            INSERT INTO meta(key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )

    def add_canon(self, text: str, decided_by: str, at: float) -> None:
        self.conn.execute(
            """
            INSERT INTO canon(text, decided_by, at) VALUES (?, ?, ?)
            ON CONFLICT(text) DO UPDATE SET
                decided_by = excluded.decided_by,
                at = excluded.at
            """,
            (text.strip(), decided_by, at),
        )

    def canon(self) -> list[dict]:
        return [
            dict(row)
            for row in self.conn.execute(
                "SELECT text, decided_by, at FROM canon ORDER BY at"
            )
        ]

    def add_lesson(self, text: str, reason: str, seat: str, at: float) -> None:
        self.conn.execute(
            "INSERT INTO lessons(text, reason, seat, at) VALUES (?, ?, ?, ?)",
            (text.strip(), reason.strip(), seat, at),
        )

    def lessons(self) -> list[dict]:
        return [
            dict(row)
            for row in self.conn.execute(
                "SELECT text, reason, seat, at FROM lessons ORDER BY at"
            )
        ]

    def claim(self, seat: str, area: str, now: float, ttl: float = LEASE_SECONDS) -> dict:
        area = (area or "").strip()
        if not area:
            return {"ok": False, "reason": "name the area you want to write in"}
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT seat, expires_at FROM leases WHERE area = ?", (area,)
            ).fetchone()
            if row and row["expires_at"] > now and row["seat"] != seat:
                self.conn.execute("COMMIT")
                return {
                    "ok": False,
                    "area": area,
                    "held_by": row["seat"],
                    "expires_at": row["expires_at"],
                }
            expires = now + ttl
            self.conn.execute(
                """
                INSERT INTO leases(area, seat, expires_at) VALUES (?, ?, ?)
                ON CONFLICT(area) DO UPDATE SET
                    seat = excluded.seat,
                    expires_at = excluded.expires_at
                """,
                (area, seat, expires),
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return {"ok": True, "area": area, "seat": seat, "expires_at": expires}

    def release(self, seat: str, area: str, now: float) -> dict:
        row = self.conn.execute(
            "SELECT seat, expires_at FROM leases WHERE area = ?", (area.strip(),)
        ).fetchone()
        if not row or row["expires_at"] <= now or row["seat"] != seat:
            return {"ok": True, "released": False}
        self.conn.execute("DELETE FROM leases WHERE area = ?", (area.strip(),))
        return {"ok": True, "released": True}

    def live_leases(self, now: float) -> list[dict]:
        return [
            dict(row)
            for row in self.conn.execute(
                """
                SELECT area, seat, expires_at FROM leases
                WHERE expires_at > ? ORDER BY area
                """,
                (now,),
            )
        ]

    def bump(self, seat: str, success: bool) -> None:
        self.conn.execute(
            """
            INSERT INTO reputation(seat, successes, failures) VALUES (?, ?, ?)
            ON CONFLICT(seat) DO UPDATE SET
                successes = successes + excluded.successes,
                failures = failures + excluded.failures
            """,
            (seat, 1 if success else 0, 0 if success else 1),
        )

    def reputation(self, seat: str) -> tuple[int, int]:
        row = self.conn.execute(
            "SELECT successes, failures FROM reputation WHERE seat = ?", (seat,)
        ).fetchone()
        if not row:
            return (0, 0)
        return (int(row["successes"]), int(row["failures"]))

    def mean(self, seat: str) -> float:
        successes, failures = self.reputation(seat)
        return (successes + 1) / (successes + failures + 2)
