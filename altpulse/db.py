"""
SQLite storage for signal history and outcome tracking.

Uses stdlib sqlite3 (no aiosqlite dependency) with a thin async wrapper
that runs blocking calls in a thread executor.
"""

import asyncio
import json
import sqlite3
import logging
import os
from datetime import datetime, timezone

from . import config as cfg

log = logging.getLogger("altpulse.db")


def _get_conn() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(cfg.SQLITE_PATH), exist_ok=True)
    conn = sqlite3.connect(cfg.SQLITE_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _init_tables(conn: sqlite3.Connection):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS signals (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp   TEXT    NOT NULL,
            symbol      TEXT    NOT NULL,
            direction   TEXT    NOT NULL,
            score       REAL    NOT NULL,
            level       TEXT    NOT NULL,
            triggers_json TEXT  NOT NULL,
            price_at_signal REAL,
            up_score    REAL,
            down_score  REAL
        );

        CREATE TABLE IF NOT EXISTS signal_outcomes (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            signal_id       INTEGER NOT NULL REFERENCES signals(id),
            price_after_1h  REAL,
            price_after_4h  REAL,
            price_after_24h REAL,
            max_move_pct    REAL,
            outcome_ts      TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_signals_ts     ON signals(timestamp);
        CREATE INDEX IF NOT EXISTS idx_signals_symbol ON signals(symbol);
        CREATE INDEX IF NOT EXISTS idx_signals_level  ON signals(level);
    """)
    conn.commit()


# ---------------------------------------------------------------------------
# Thin async wrappers (run in default executor)
# ---------------------------------------------------------------------------

_conn: sqlite3.Connection | None = None


async def init_db():
    """Initialize database (create tables if needed). Call once at startup."""
    global _conn
    loop = asyncio.get_running_loop()
    _conn = await loop.run_in_executor(None, _get_conn)
    await loop.run_in_executor(None, _init_tables, _conn)
    log.info("Database initialized at %s", cfg.SQLITE_PATH)


async def close_db():
    global _conn
    if _conn:
        _conn.close()
        _conn = None


async def insert_signal(
    symbol: str,
    direction: str,
    score: float,
    level: str,
    triggers: dict,
    price: float,
    up_score: float,
    down_score: float,
) -> int:
    """Insert a new signal row, return its id."""
    loop = asyncio.get_running_loop()
    ts = datetime.now(timezone.utc).isoformat()
    # Strip non-serialisable keys from triggers
    clean = {k: v for k, v in triggers.items()
             if not isinstance(v, (list,)) or k != "oi_values"}

    def _insert():
        cur = _conn.execute(
            """INSERT INTO signals
               (timestamp, symbol, direction, score, level, triggers_json,
                price_at_signal, up_score, down_score)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (ts, symbol, direction, score, level,
             json.dumps(clean, default=str), price, up_score, down_score),
        )
        _conn.commit()
        return cur.lastrowid

    return await loop.run_in_executor(None, _insert)


async def get_recent_signals(symbol: str | None = None, hours: int = 24,
                             limit: int = 100) -> list[dict]:
    """Return recent signals, optionally filtered by symbol."""
    loop = asyncio.get_running_loop()

    def _query():
        from datetime import timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        if symbol:
            rows = _conn.execute(
                "SELECT * FROM signals WHERE symbol=? AND timestamp>? ORDER BY timestamp DESC LIMIT ?",
                (symbol, cutoff, limit),
            ).fetchall()
        else:
            rows = _conn.execute(
                "SELECT * FROM signals WHERE timestamp>? ORDER BY timestamp DESC LIMIT ?",
                (cutoff, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    return await loop.run_in_executor(None, _query)


async def get_signal_stats(hours: int = 168) -> dict:
    """Return basic hit-rate stats for the last *hours*."""
    loop = asyncio.get_running_loop()

    def _query():
        from datetime import timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        total = _conn.execute(
            "SELECT COUNT(*) FROM signals WHERE timestamp>?", (cutoff,)
        ).fetchone()[0]
        by_level = _conn.execute(
            "SELECT level, COUNT(*) FROM signals WHERE timestamp>? GROUP BY level",
            (cutoff,),
        ).fetchall()
        return {"total": total, "by_level": {r[0]: r[1] for r in by_level}}

    return await loop.run_in_executor(None, _query)


async def was_recently_signaled(symbol: str, direction: str,
                                minutes: int = 60) -> bool:
    """Check if we already emitted a signal for this symbol+direction recently."""
    loop = asyncio.get_running_loop()

    def _check():
        from datetime import timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
        row = _conn.execute(
            "SELECT id FROM signals WHERE symbol=? AND direction=? AND timestamp>? LIMIT 1",
            (symbol, direction, cutoff),
        ).fetchone()
        return row is not None

    return await loop.run_in_executor(None, _check)
