"""Persistent, read-only signal journal for IA Trader IQ Option.

No broker orders are placed. This module does not fetch market data or
schedule background jobs. Settlement requires verified historical prices.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

DB_PATH = Path(os.environ.get("SIGNALS_DB_PATH", "/data/signals.db"))
EXPIRY_MINUTES = 5


def _utc(value: datetime | str) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("O horário precisa conter fuso horário (ex.: +00:00).")
    return value.astimezone(timezone.utc)


def _iso(value: datetime | str) -> str:
    return _utc(value).isoformat(timespec="seconds")


@contextmanager
def _connection() -> Iterator[sqlite3.Connection]:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(DB_PATH), timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout = 15000")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def init_db() -> None:
    """Create schema. Call once during application startup."""
    with _connection() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                asset_id INTEGER NOT NULL,
                asset TEXT NOT NULL,
                direction TEXT NOT NULL CHECK(direction IN ('CALL','PUT')),
                signal_candle_at TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                entry_at TEXT NOT NULL,
                expiry_at TEXT NOT NULL,
                entry_price REAL,
                exit_price REAL,
                result TEXT NOT NULL DEFAULT 'PENDING'
                    CHECK(result IN ('PENDING','WIN','LOSS','TIE','UNVERIFIABLE')),
                settled_at TEXT,
                strategy TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'IQ Option MCP',
                execution_enabled INTEGER NOT NULL DEFAULT 0 CHECK(execution_enabled = 0),
                UNIQUE(asset_id, signal_candle_at, strategy)
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS ix_signals_result ON signals(result)")
        db.execute("CREATE INDEX IF NOT EXISTS ix_signals_expiry ON signals(expiry_at)")


def register_signal(
    *,
    asset_id: int,
    asset: str,
    direction: str,
    signal_candle_at: datetime | str,
    entry_at: datetime | str,
    strategy: str = "dual_timeframe_confirmation_v0.8.1",
    observed_at: datetime | str | None = None,
) -> dict[str, Any]:
    """Register a confirmed signal without assuming an actual trade.

    `entry_at` must be the next 1m candle open (not the signal candle).
    It is a planned theoretical entry, not proof of broker execution.
    """
    if direction not in ("CALL", "PUT"):
        raise ValueError("Somente sinais CALL ou PUT podem ser registrados.")
    if asset_id not in (76, 81, 85):
        raise ValueError("asset_id não suportado.")
    if not asset.strip() or not strategy.strip():
        raise ValueError("asset e strategy são obrigatórios.")
    candle = _utc(signal_candle_at)
    entry = _utc(entry_at)
    observed = _utc(observed_at or datetime.now(timezone.utc))
    if entry <= candle:
        raise ValueError("entry_at deve ser posterior ao candle de sinal.")
    expiry = entry + timedelta(minutes=EXPIRY_MINUTES)
    init_db()
    with _connection() as db:
        cursor = db.execute("""
            INSERT OR IGNORE INTO signals
            (asset_id, asset, direction, signal_candle_at, observed_at,
             entry_at, expiry_at, strategy)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (asset_id, asset.strip(), direction, _iso(candle),
              _iso(observed), _iso(entry), _iso(expiry), strategy.strip()))
        row = db.execute("""
            SELECT * FROM signals
            WHERE asset_id=? AND signal_candle_at=? AND strategy=?
        """, (asset_id, _iso(candle), strategy.strip())).fetchone()
        result = dict(row)
        result["created"] = cursor.rowcount == 1
        return result


def settle_signal(
    signal_id: int,
    *,
    entry_price: float,
    exit_price: float,
    verified_entry_at: datetime | str,
    verified_expiry_at: datetime | str,
    source: str = "IQ Option MCP historical candles",
) -> dict[str, Any]:
    """Settle only after validating exact entry/expiry candle timestamps.

    Caller must provide prices from complete, verified, contiguous candles.
    Prices must correspond to the stored entry_at and expiry_at timestamps.
    No order is sent. Results are theoretical.
    """
    from math import isfinite

    if not all(isfinite(float(p)) and float(p) > 0 for p in (entry_price, exit_price)):
        raise ValueError("Os preços devem ser positivos e finitos.")
    if not source.strip():
        raise ValueError("A fonte de preços deve ser identificada.")
    with _connection() as db:
        row = db.execute("SELECT * FROM signals WHERE id=?", (signal_id,)).fetchone()
        if row is None:
            raise ValueError("Sinal não encontrado.")
        if row["result"] != "PENDING":
            raise ValueError("Sinal já foi finalizado; não será sobrescrito.")
        if _iso(verified_entry_at) != row["entry_at"]:
            raise ValueError("Horário de entrada não corresponde ao registro.")
        if _iso(verified_expiry_at) != row["expiry_at"]:
            raise ValueError("Horário de expiração não corresponde ao registro.")
        if datetime.now(timezone.utc) < _utc(row["expiry_at"]):
            raise ValueError("A expiração ainda não ocorreu.")
        change = float(exit_price) - float(entry_price)
        if change == 0:
            outcome = "TIE"
        elif (change > 0 and row["direction"] == "CALL") or (change < 0 and row["direction"] == "PUT"):
            outcome = "WIN"
        else:
            outcome = "LOSS"
        db.execute("""
            UPDATE signals
            SET entry_price=?, exit_price=?, result=?, settled_at=?, source=?
            WHERE id=? AND result='PENDING'
        """, (float(entry_price), float(exit_price), outcome,
              _iso(datetime.now(timezone.utc)), source.strip(), signal_id))
        return dict(db.execute("SELECT * FROM signals WHERE id=?", (signal_id,)).fetchone())


def list_signals(*, limit: int = 100, result: str | None = None) -> list[dict[str, Any]]:
    if not 1 <= limit <= 500:
        raise ValueError("limit deve estar entre 1 e 500.")
    init_db()
    with _connection() as db:
        if result is None:
            rows = db.execute("SELECT * FROM signals ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        else:
            if result not in ("PENDING", "WIN", "LOSS", "TIE", "UNVERIFIABLE"):
                raise ValueError("Resultado inválido.")
            rows = db.execute("SELECT * FROM signals WHERE result=? ORDER BY id DESC LIMIT ?", (result, limit)).fetchall()
        return [dict(row) for row in rows]


def summary() -> dict[str, Any]:
    init_db()
    with _connection() as db:
        counts = {row["result"]: row["n"] for row in db.execute(
            "SELECT result, COUNT(*) AS n FROM signals GROUP BY result")}
    wins, losses = counts.get("WIN", 0), counts.get("LOSS", 0)
    decided = wins + losses
    return {
        "total": sum(counts.values()),
        "pending": counts.get("PENDING", 0),
        "win": wins,
        "loss": losses,
        "tie": counts.get("TIE", 0),
        "unverifiable": counts.get("UNVERIFIABLE", 0),
        "win_rate_percent_excluding_ties": round(100 * wins / decided, 2) if decided else None,
        "execution_enabled": False,
        "note": "Resultados teóricos; não comprovam execução ou rentabilidade.",
    }
