"""
Histórico próprio de candles para IA Trader IQ Option.

Armazena candles OHLC em SQLite no Volume persistente do Railway.
Este módulo apenas consulta dados e grava histórico; não executa ordens.
"""

import asyncio
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.mcp_client import get_iqoption_candles

DB_PATH = os.getenv("HISTORY_DB_PATH", "/data/market_history.db")
ASSETS = {76: "EUR/USD", 81: "GBP/USD", 85: "USD/JPY"}
TIMEFRAMES = ("1m", "5m")
POLL_SECONDS = 60
INITIAL_BACKFILL_COUNT = 1000
INCREMENTAL_COUNT = 50


def _connect():
    path = Path(DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_history_db():
    with _connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS market_candles (
                asset_id INTEGER NOT NULL,
                asset TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                timestamp REAL NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                collected_at TEXT NOT NULL,
                PRIMARY KEY (asset_id, timeframe, timestamp)
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_market_candles_lookup
            ON market_candles(asset_id, timeframe, timestamp)
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS collection_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL,
                candles_inserted INTEGER NOT NULL DEFAULT 0,
                details TEXT
            )
        """)


def _to_epoch(value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    raw = str(value).strip()
    try:
        return float(raw)
    except ValueError:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()


def save_candles(asset_id: int, asset: str, timeframe: str,
                 candles: list[dict]) -> int:
    if asset_id not in ASSETS or timeframe not in TIMEFRAMES:
        raise ValueError("Ativo ou período não suportado.")
    now = datetime.now(timezone.utc).isoformat()
    rows = []
    for candle in candles:
        ts = _to_epoch(candle["timestamp"])
        o, h, l, c = (float(candle[k]) for k in ("open", "high", "low", "close"))
        if min(o, h, l, c) <= 0 or h < max(o, c, l) or l > min(o, c, h):
            continue
        rows.append((asset_id, asset, timeframe, ts, o, h, l, c, now))
    if not rows:
        return 0
    with _connect() as conn:
        before = conn.total_changes
        conn.executemany("""
            INSERT INTO market_candles
            (asset_id, asset, timeframe, timestamp, open, high, low, close, collected_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(asset_id, timeframe, timestamp) DO UPDATE SET
                open=excluded.open, high=excluded.high,
                low=excluded.low, close=excluded.close,
                collected_at=excluded.collected_at
        """, rows)
        return conn.total_changes - before


def get_history(asset_id: int, timeframe: str, limit: int = 5000) -> list[dict]:
    if asset_id not in ASSETS or timeframe not in TIMEFRAMES:
        raise ValueError("Ativo ou período não suportado.")
    if not 1 <= limit <= 100000:
        raise ValueError("limit deve estar entre 1 e 100000.")
    with _connect() as conn:
        rows = conn.execute("""
            SELECT timestamp, open, high, low, close
            FROM market_candles
            WHERE asset_id=? AND timeframe=?
            ORDER BY timestamp DESC LIMIT ?
        """, (asset_id, timeframe, limit)).fetchall()
    return [
        {"timestamp": str(row["timestamp"]), "open": row["open"],
         "high": row["high"], "low": row["low"], "close": row["close"]}
        for row in reversed(rows)
    ]


def history_summary() -> dict:
    with _connect() as conn:
        rows = conn.execute("""
            SELECT asset_id, asset, timeframe, COUNT(*) AS candles,
                   MIN(timestamp) AS first_ts, MAX(timestamp) AS last_ts
            FROM market_candles
            GROUP BY asset_id, asset, timeframe
            ORDER BY asset_id, timeframe
        """).fetchall()
        latest_run = conn.execute("""
            SELECT started_at, finished_at, status, candles_inserted, details
            FROM collection_runs ORDER BY id DESC LIMIT 1
        """).fetchone()
        db_bytes = Path(DB_PATH).stat().st_size if Path(DB_PATH).exists() else 0

    series = []
    for row in rows:
        series.append({
            "asset_id": row["asset_id"],
            "asset": row["asset"],
            "timeframe": row["timeframe"],
            "candles": row["candles"],
            "first_candle_utc": datetime.fromtimestamp(row["first_ts"], timezone.utc).isoformat(),
            "last_candle_utc": datetime.fromtimestamp(row["last_ts"], timezone.utc).isoformat(),
        })
    return {
        "database": DB_PATH,
        "database_size_bytes": db_bytes,
        "series": series,
        "latest_collection": dict(latest_run) if latest_run else None,
        "execution_enabled": False,
    }


async def collect_once(
    backfill: bool = False,
    timeframes: tuple[str, ...] | None = None,
) -> dict:
    init_history_db()
    started = datetime.now(timezone.utc).isoformat()
    inserted_total = 0
    details = []
    status = "success"

    selected_timeframes = timeframes or TIMEFRAMES
    for asset_id, asset in ASSETS.items():
        for timeframe in selected_timeframes:
            try:
                count = INITIAL_BACKFILL_COUNT if backfill else INCREMENTAL_COUNT
                response = await get_iqoption_candles(
                    asset_id=asset_id,
                    timeframe=timeframe,
                    count=count,
                )
                if not response.get("success"):
                    raise RuntimeError("Consulta de candles sem sucesso.")
                raw_candles = response.get("candles")
                for _ in range(5):
                    if isinstance(raw_candles, dict) and "candles" in raw_candles:
                        raw_candles = raw_candles["candles"]
                    else:
                        break
                if not isinstance(raw_candles, list):
                    raise ValueError("Formato de candles inválido.")
                normalized = []
                for item in raw_candles:
                    if not isinstance(item, dict):
                        continue
                    timestamp = item.get("from", item.get("timestamp"))
                    high = item.get("max", item.get("high"))
                    low = item.get("min", item.get("low"))
                    if timestamp is None or high is None or low is None:
                        continue
                    normalized.append({
                        "timestamp": str(timestamp),
                        "open": float(item["open"]),
                        "high": float(high),
                        "low": float(low),
                        "close": float(item["close"]),
                    })
                normalized.sort(key=lambda candle: _to_epoch(candle["timestamp"]))
                if len(normalized) < 2:
                    raise ValueError("Poucos candles válidos recebidos.")
                inserted = save_candles(asset_id, asset, timeframe, normalized)
                inserted_total += inserted
                details.append({
                    "asset": asset, "timeframe": timeframe,
                    "received": len(normalized), "stored_or_updated": inserted,
                    "status": "success",
                })
            except Exception as exc:
                status = "partial" if details else "error"
                details.append({
                    "asset": asset, "timeframe": timeframe,
                    "status": "error", "error": type(exc).__name__,
                })

    finished = datetime.now(timezone.utc).isoformat()
    with _connect() as conn:
        conn.execute("""
            INSERT INTO collection_runs
            (started_at, finished_at, status, candles_inserted, details)
            VALUES (?, ?, ?, ?, ?)
        """, (started, finished, status, inserted_total, str(details)))

    return {
        "status": status,
        "candles_inserted_or_updated": inserted_total,
        "details": details,
        "execution_enabled": False,
    }


async def collector_loop():
    """Coleta incremental a cada minuto. Executar em uma única réplica."""
    init_history_db()
    # Carga inicial limitada, uma única vez por série: o UPSERT evita duplicatas.
    summary = history_summary()
    existing = {
        (item["asset_id"], item["timeframe"])
        for item in summary["series"]
    }
    needs_backfill = len(existing) < len(ASSETS) * len(TIMEFRAMES)
    await collect_once(backfill=needs_backfill)

    while True:
        await asyncio.sleep(POLL_SECONDS)
        # Três consultas de 1m por minuto; consultas de 5m a cada cinco minutos.
        await collect_once(backfill=False, timeframes=("1m",))
        minute = datetime.now(timezone.utc).minute
        if minute % 5 == 0:
            await collect_once(backfill=False, timeframes=("5m",))
