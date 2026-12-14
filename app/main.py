
import asyncio
import logging
import os
import sqlite3
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.analysis import analyze_candles
from app.backtest import run_backtest, run_backtest_comparison
from app.monitor import (
    init_db,
    register_signal,
    list_signals,
    summary as monitor_summary,
)
from app.mcp_client import (
    inspect_iqoption_mcp,
    get_iqoption_assets,
    get_iqoption_candles,
)

from app.history import (
    init_history_db,
    collector_loop,
    history_summary,
    get_history,
)


APP_VERSION = "0.18.0"

app = FastAPI(
    title="IA Trader IQ Option",
    version=APP_VERSION,
    description=(
        "API de análise técnica, confirmação em dois tempos gráficos "
        "e backtest histórico. Somente leitura. Não executa operações."
    ),
)

ASSET_BY_ID = {
    76: "EUR/USD",
    81: "GBP/USD",
    85: "USD/JPY",
}

ENTRY_TIMEFRAME = "1m"
TREND_TIMEFRAME = "5m"
SUGGESTED_EXPIRY_MINUTES = 5


def _timestamp_to_datetime(value: str):
    """Converte timestamps epoch ou ISO para datetime UTC."""

    raw = str(value).strip()

    try:
        return datetime.fromtimestamp(
            float(raw),
            tz=timezone.utc,
        )
    except ValueError:
        parsed = datetime.fromisoformat(
            raw.replace("Z", "+00:00")
        )

        if parsed.tzinfo is None:
            raise ValueError("Timestamp sem fuso horário.")

        return parsed.astimezone(timezone.utc)


history_collector_task: asyncio.Task | None = None
logger = logging.getLogger("ia_trader.history")


@app.on_event("startup")
async def initialize_signal_monitor():
    """Inicializa os bancos e inicia a coleta contínua em segundo plano."""
    global history_collector_task
    init_db()
    init_history_db()

    enabled = os.getenv("HISTORY_COLLECTOR_ENABLED", "true").strip().lower()
    if enabled in ("1", "true", "yes", "on"):
        if history_collector_task is None or history_collector_task.done():
            history_collector_task = asyncio.create_task(
                collector_loop(),
                name="market-history-collector",
            )
        logger.info("Coletor de histórico iniciado.")
    else:
        logger.info("Coletor de histórico desativado por variável de ambiente.")


@app.on_event("shutdown")
async def stop_history_collector():
    """Encerra o coletor de forma limpa no desligamento do serviço."""
    global history_collector_task
    if history_collector_task is not None:
        history_collector_task.cancel()
        try:
            await history_collector_task
        except asyncio.CancelledError:
            pass
        history_collector_task = None


class Candle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timestamp: str = Field(min_length=1, max_length=64)
    open: float = Field(gt=0)
    high: float = Field(gt=0)
    low: float = Field(gt=0)
    close: float = Field(gt=0)

    @model_validator(mode="after")
    def validate_ohlc(self):
        if self.high < max(
            self.open,
            self.close,
            self.low,
        ):
            raise ValueError(
                "A máxima deve ser o maior valor do candle."
            )

        if self.low > min(
            self.open,
            self.close,
            self.high,
        ):
            raise ValueError(
                "A mínima deve ser o menor valor do candle."
            )

        return self


class AnalyzeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asset: Literal["EUR/USD", "GBP/USD", "USD/JPY"]
    timeframe: Literal["1m", "5m"]
    candles: list[Candle] = Field(
        min_length=50,
        max_length=500,
    )


def normalize_market_candles(data) -> list[dict]:
    """Converte os candles da IQ Option para o formato interno."""

    for _ in range(5):
        if isinstance(data, dict) and "candles" in data:
            data = data["candles"]
        else:
            break

    if not isinstance(data, list):
        raise ValueError(
            "Formato de candles recebido da IQ Option inválido."
        )

    normalized = []

    for index, item in enumerate(data):
        if not isinstance(item, dict):
            raise ValueError(
                f"Candle inválido na posição {index}."
            )

        try:
            timestamp = item.get(
                "from",
                item.get("timestamp"),
            )

            if timestamp is None:
                raise ValueError("Timestamp ausente.")

            high_value = item.get(
                "max",
                item.get("high"),
            )
            low_value = item.get(
                "min",
                item.get("low"),
            )

            if high_value is None or low_value is None:
                raise ValueError(
                    "Máxima ou mínima ausente."
                )

            candle = {
                "timestamp": str(timestamp),
                "open": float(item["open"]),
                "high": float(high_value),
                "low": float(low_value),
                "close": float(item["close"]),
            }

            validated = Candle.model_validate(candle)
            normalized.append(validated.model_dump())

        except Exception as exc:
            raise ValueError(
                f"Não foi possível validar o candle {index}."
            ) from exc

    normalized.sort(
        key=lambda candle: _timestamp_to_datetime(
            candle["timestamp"]
        )
    )

    if len(normalized) < 50:
        raise ValueError(
            "A IQ Option retornou menos de 50 candles válidos."
        )

    return normalized


def run_analysis(request: AnalyzeRequest) -> dict:
    """Executa a análise técnica de um único período."""

    try:
        result = analyze_candles(
            [
                candle.model_dump()
                for candle in request.candles
            ]
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc

    result.update({
        "asset": request.asset,
        "timeframe": request.timeframe,
    })

    return result


def classify_trend(analysis: dict) -> str:
    """
    Identifica a direção técnica independentemente da confirmação
    operacional do sinal.
    """

    trend = str(
        analysis.get("trend_direction", "")
    ).strip().upper()

    if trend in ("ALTA", "BAIXA"):
        return trend

    return "INDEFINIDA"


async def fetch_and_analyze(
    asset_id: int,
    asset: str,
    timeframe: Literal["1m", "5m"],
    count: int,
) -> tuple[dict, list[dict]]:
    """Consulta candles na IQ Option e executa a análise."""

    market_data = await get_iqoption_candles(
        asset_id=asset_id,
        timeframe=timeframe,
        count=count,
    )

    if not market_data.get("success"):
        raise RuntimeError(
            f"Falha ao buscar candles no período {timeframe}."
        )

    normalized = normalize_market_candles(
        market_data.get("candles")
    )

    request = AnalyzeRequest(
        asset=asset,
        timeframe=timeframe,
        candles=normalized[-count:],
    )

    return run_analysis(request), normalized


@app.get("/")
def root():
    return {
        "name": "IA Trader IQ Option",
        "version": APP_VERSION,
        "status": "online",
        "mode": "signals_only",
        "strategy": "dual_timeframe_confirmation",
        "backtest_enabled": True,
        "dual_source_backtest_enabled": True,
        "monitoring_dashboard": "/dashboard",
        "execution_enabled": False,
    }


@app.get("/health")
def health():
    return {
        "status": "ok",
        "version": APP_VERSION,
        "execution_enabled": False,
    }


@app.get("/api/status")
async def status():
    configured = bool(
        os.getenv("IQOPTION_MCP_URL")
        and os.getenv("IQOPTION_MCP_TOKEN")
    )

    mcp_status = await inspect_iqoption_mcp()

    return {
        "service": "online",
        "version": APP_VERSION,
        "iqoption_mcp_configured": configured,
        "iqoption_mcp_connected": mcp_status.get(
            "connected",
            False,
        ),
        "mcp_tools_count": mcp_status.get(
            "tools_count",
            0,
        ),
        "mcp_tools": mcp_status.get("tools", []),
        "capabilities": mcp_status.get(
            "capabilities",
            [],
        ),
        "capabilities_error": mcp_status.get(
            "capabilities_error"
        ),
        "mcp_error": mcp_status.get("error"),
        "market_data_query": True,
        "live_market_data": False,
        "backtest_enabled": True,
        "order_execution": False,
        "supported_assets": [
            "EUR/USD",
            "GBP/USD",
            "USD/JPY",
        ],
        "supported_asset_ids": {
            "EUR/USD": 76,
            "GBP/USD": 81,
            "USD/JPY": 85,
        },
        "supported_timeframes": ["1m", "5m"],
        "strategy": "dual_timeframe_confirmation",
        "entry_timeframe": ENTRY_TIMEFRAME,
        "trend_timeframe": TREND_TIMEFRAME,
        "suggested_expiry_minutes": SUGGESTED_EXPIRY_MINUTES,
        "signal_monitor_enabled": True,
        "signal_database": "/data/signals.db",
        "execution_enabled": False,
    }


@app.get("/api/monitor/summary")
def get_monitor_summary():
    """Resumo dos sinais teóricos armazenados no Volume."""
    return monitor_summary()


@app.get("/api/monitor/signals")
def get_monitor_signals(
    limit: int = Query(default=100, ge=1, le=500),
    result: Literal[
        "PENDING",
        "WIN",
        "LOSS",
        "TIE",
        "UNVERIFIABLE",
    ] | None = None,
):
    """Lista sinais registrados; não representa ordens executadas."""

    try:
        return {
            "items": list_signals(
                limit=limit,
                result=result,
            ),
            "execution_enabled": False,
        }

    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc


@app.get("/api/history/summary")
def get_market_history_summary():
    """Mostra a quantidade e o intervalo de candles acumulados no Volume."""
    try:
        return history_summary()
    except Exception as exc:
        logger.exception("Falha ao consultar resumo do histórico.")
        raise HTTPException(
            status_code=500,
            detail={
                "message": "Não foi possível consultar o histórico de mercado.",
                "error": type(exc).__name__,
            },
        ) from exc


@app.get("/api/history/candles")
def get_market_history_candles(
    asset_id: int = Query(gt=0),
    timeframe: Literal["1m", "5m"] = "1m",
    limit: int = Query(default=5000, ge=1, le=100000),
):
    """Consulta candles já acumulados no banco histórico próprio."""
    try:
        items = get_history(
            asset_id=asset_id,
            timeframe=timeframe,
            limit=limit,
        )
        return {
            "asset_id": asset_id,
            "asset": ASSET_BY_ID.get(asset_id),
            "timeframe": timeframe,
            "count": len(items),
            "candles": items,
            "data_source": "Railway Volume / SQLite",
            "execution_enabled": False,
        }
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Falha ao consultar candles do histórico.")
        raise HTTPException(
            status_code=500,
            detail={
                "message": "Não foi possível consultar candles armazenados.",
                "error": type(exc).__name__,
            },
        ) from exc



def _monitoring_database_runs(days: int = 7) -> list[dict]:
    """Resumo diário das execuções de coleta registradas no SQLite."""
    db_path = os.getenv("HISTORY_DB_PATH", "/data/market_history.db")
    path = Path(db_path)
    if not path.exists():
        return []
    with sqlite3.connect(str(path), timeout=10) as conn:
        rows = conn.execute(
            """
            SELECT strftime('%Y-%m-%d', started_at) AS day,
                   COUNT(*) AS runs,
                   SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS successful_runs,
                   SUM(CASE WHEN status IN ('partial', 'error') THEN 1 ELSE 0 END) AS failed_runs,
                   SUM(candles_inserted) AS candles_processed
            FROM collection_runs
            WHERE datetime(started_at) >= datetime('now', ?)
            GROUP BY strftime('%Y-%m-%d', started_at)
            ORDER BY day
            """,
            (f"-{days} days",),
        ).fetchall()
    return [
        {
            "date": row[0],
            "runs": row[1] or 0,
            "successful_runs": row[2] or 0,
            "failed_runs": row[3] or 0,
            "candles_processed": row[4] or 0,
        }
        for row in rows
    ]


@app.get("/api/monitoring/dashboard")
def monitoring_dashboard_data():
    """Estado consolidado da API, coletor, banco e seis séries de candles."""
    try:
        summary_data = history_summary()
        now = datetime.now(timezone.utc)
        expected = {
            (asset_id, timeframe)
            for asset_id in ASSET_BY_ID
            for timeframe in ("1m", "5m")
        }
        found = set()
        monitored_series = []
        alerts = []

        for item in summary_data.get("series", []):
            asset_id = int(item["asset_id"])
            timeframe = item["timeframe"]
            found.add((asset_id, timeframe))
            last_dt = _timestamp_to_datetime(item["last_candle_utc"])
            age_seconds = max(0, int((now - last_dt).total_seconds()))
            threshold = 180 if timeframe == "1m" else 600
            health_state = "healthy" if age_seconds <= threshold else "stale"
            if health_state != "healthy":
                alerts.append({
                    "level": "warning",
                    "message": (
                        f'{item["asset"]} {timeframe}: último candle há '
                        f'{age_seconds // 60} min.'
                    ),
                })
            monitored_series.append({
                **item,
                "age_seconds": age_seconds,
                "health": health_state,
                "stale_after_seconds": threshold,
            })

        for asset_id, timeframe in sorted(expected - found):
            alerts.append({
                "level": "critical",
                "message": f"Série ausente: {ASSET_BY_ID[asset_id]} {timeframe}.",
            })

        collector_enabled = os.getenv(
            "HISTORY_COLLECTOR_ENABLED", "true"
        ).strip().lower() in ("1", "true", "yes", "on")
        collector_running = (
            history_collector_task is not None
            and not history_collector_task.done()
        )
        if collector_enabled and not collector_running:
            alerts.append({
                "level": "critical",
                "message": "Tarefa do coletor não está em execução.",
            })
        if not collector_enabled:
            alerts.append({
                "level": "warning",
                "message": "Coletor desativado por variável de ambiente.",
            })

        latest = summary_data.get("latest_collection")
        if latest and latest.get("status") != "success":
            alerts.append({
                "level": "warning",
                "message": f'Última coleta terminou com status {latest.get("status")}.',
            })
        if not latest:
            alerts.append({
                "level": "warning",
                "message": "Ainda não há execução de coleta registrada.",
            })

        total_candles = sum(int(item.get("candles", 0)) for item in monitored_series)
        database_size = int(summary_data.get("database_size_bytes", 0))
        healthy_count = sum(1 for item in monitored_series if item["health"] == "healthy")

        return {
            "version": APP_VERSION,
            "checked_at_utc": now.isoformat(),
            "api": {"status": "online"},
            "collector": {
                "enabled": collector_enabled,
                "running": collector_running,
                "replica_expectation": 1,
            },
            "database": {
                "path": summary_data.get("database"),
                "size_bytes": database_size,
                "size_mb": round(database_size / (1024 * 1024), 2),
                "total_candles": total_candles,
                "series_expected": len(expected),
                "series_found": len(found),
                "series_healthy": healthy_count,
            },
            "latest_collection": latest,
            "series": monitored_series,
            "alerts": alerts,
            "daily_collection": _monitoring_database_runs(7),
            "execution_enabled": False,
        }
    except Exception as exc:
        logger.exception("Falha ao montar painel de monitoramento.")
        raise HTTPException(
            status_code=500,
            detail={
                "message": "Não foi possível montar o painel de monitoramento.",
                "error": type(exc).__name__,
            },
        ) from exc




@app.get("/api/analytics/summary")
def analytics_summary(
    payout: float = Query(default=0.87, gt=0, le=1),
    stake: float = Query(default=10.0, gt=0),
    limit: int = Query(default=100000, ge=100, le=100000),
):
    """
    Painel analítico calculado exclusivamente com o banco histórico local.
    Não consulta a corretora e não executa operações.
    """
    assets = []
    errors = []
    all_hours = {}

    for asset_id, asset_name in ASSET_BY_ID.items():
        try:
            candles_1m = get_history(asset_id, "1m", limit)
            candles_5m = get_history(asset_id, "5m", limit)

            if len(candles_1m) < 100 or len(candles_5m) < 100:
                assets.append({
                    "asset_id": asset_id,
                    "asset": asset_name,
                    "status": "insufficient_history",
                    "candles": {"1m": len(candles_1m), "5m": len(candles_5m)},
                    "message": "Histórico insuficiente: mínimo de 100 candles por período.",
                })
                continue

            result = run_backtest(
                candles_1m=candles_1m,
                candles_5m=candles_5m,
                asset=asset_name,
                payout=payout,
                stake=stake,
            )
            stats = result.get("statistics", {})
            overall = stats.get("overall", {})
            call_stats = stats.get("call", {})
            put_stats = stats.get("put", {})
            by_hour = stats.get("by_hour_utc", {})
            chronological = result.get("chronological_validation", {})
            development = chronological.get("development", {}).get("overall", {})
            out_of_sample = chronological.get("out_of_sample", {}).get("overall", {})
            data_quality = result.get("data_quality", {})

            first_1m = _timestamp_to_datetime(candles_1m[0]["timestamp"])
            last_1m = _timestamp_to_datetime(candles_1m[-1]["timestamp"])
            first_5m = _timestamp_to_datetime(candles_5m[0]["timestamp"])
            last_5m = _timestamp_to_datetime(candles_5m[-1]["timestamp"])
            oos_count = int(out_of_sample.get("total_trades", 0))
            validation_quality = (
                "amostra_minima_atingida" if oos_count >= 30
                else "amostra_pequena"
            )

            for hour, metrics in by_hour.items():
                slot = all_hours.setdefault(hour, {
                    "hour_utc": hour,
                    "total_trades": 0,
                    "wins": 0,
                    "losses": 0,
                    "net_profit": 0.0,
                })
                slot["total_trades"] += int(metrics.get("total_trades", 0))
                slot["wins"] += int(metrics.get("wins", 0))
                slot["losses"] += int(metrics.get("losses", 0))
                slot["net_profit"] += float(metrics.get("net_profit", 0.0))

            assets.append({
                "asset_id": asset_id,
                "asset": asset_name,
                "status": "ok",
                "candles": {"1m": len(candles_1m), "5m": len(candles_5m)},
                "overall": {
                    "total_trades": int(overall.get("total_trades", 0)),
                    "wins": int(overall.get("wins", 0)),
                    "losses": int(overall.get("losses", 0)),
                    "ties": int(overall.get("ties", 0)),
                    "accuracy_percent": float(overall.get("accuracy_percent", 0.0)),
                    "net_profit": float(overall.get("net_profit", 0.0)),
                    "profit_factor": overall.get("profit_factor"),
                    "max_drawdown": float(overall.get("max_drawdown", 0.0)),
                },
                "directions": {
                    "CALL": {
                        "total_trades": int(call_stats.get("total_trades", 0)),
                        "wins": int(call_stats.get("wins", 0)),
                        "losses": int(call_stats.get("losses", 0)),
                        "accuracy_percent": float(call_stats.get("accuracy_percent", 0.0)),
                        "net_profit": float(call_stats.get("net_profit", 0.0)),
                    },
                    "PUT": {
                        "total_trades": int(put_stats.get("total_trades", 0)),
                        "wins": int(put_stats.get("wins", 0)),
                        "losses": int(put_stats.get("losses", 0)),
                        "accuracy_percent": float(put_stats.get("accuracy_percent", 0.0)),
                        "net_profit": float(put_stats.get("net_profit", 0.0)),
                    },
                },
                "by_hour_utc": by_hour,
                "validation": {
                    "development": development,
                    "out_of_sample": out_of_sample,
                    "development_sample_percent": chronological.get("development_sample_percent", 70),
                    "validation_sample_percent": chronological.get("validation_sample_percent", 30),
                    "out_of_sample_trade_count": oos_count,
                    "quality": validation_quality,
                    "note": chronological.get("note", "Separação cronológica de desenvolvimento e teste."),
                },
                "validation_quality": validation_quality,
                "diagnostics": result.get("diagnostics", {}),
                "condition_lab": result.get("condition_lab", {}),
                "temporal_stability": result.get("temporal_stability", {}),
                "diagnostic_note": result.get("diagnostic_note", ""),
                "data_quality": {
                    **data_quality,
                    "first_1m_utc": first_1m.isoformat(),
                    "last_1m_utc": last_1m.isoformat(),
                    "first_5m_utc": first_5m.isoformat(),
                    "last_5m_utc": last_5m.isoformat(),
                    "span_1m_hours": round((last_1m-first_1m).total_seconds()/3600, 2),
                    "span_5m_hours": round((last_5m-first_5m).total_seconds()/3600, 2),
                },
                "warning": result.get("warning"),
            })
        except Exception as exc:
            logger.exception("Falha na análise histórica de %s.", asset_name)
            errors.append({
                "asset": asset_name,
                "error": type(exc).__name__,
            })
            assets.append({
                "asset_id": asset_id,
                "asset": asset_name,
                "status": "error",
                "message": "Não foi possível calcular o backtest deste ativo.",
            })

    hours = []
    for hour, metrics in sorted(all_hours.items()):
        decided = metrics["wins"] + metrics["losses"]
        metrics["accuracy_percent"] = round(
            metrics["wins"] / decided * 100, 2
        ) if decided else 0.0
        metrics["net_profit"] = round(metrics["net_profit"], 2)
        hours.append(metrics)

    return {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "data_source": "Railway SQLite /data/market_history.db",
        "parameters": {
            "payout": payout,
            "stake": stake,
            "expiry_minutes": SUGGESTED_EXPIRY_MINUTES,
            "limit_per_timeframe": limit,
        },
        "assets": assets,
        "combined_hours_utc": hours,
        "errors": errors,
        "execution_enabled": False,
        "disclaimer": (
            "Análise retrospectiva experimental. Amostras pequenas, "
            "custos, payout e condições futuras podem alterar os resultados. "
            "Não representa recomendação nem executa operações."
        ),
    }





@app.get("/api/lab/payout-sensitivity")
def lab_payout_sensitivity(
    stake: float = Query(default=10.0, gt=0, le=10000),
    limit: int = Query(default=100000, ge=100, le=100000),
):
    """Compara cenários de payout sobre os mesmos sinais históricos.

    Não altera indicadores, sinais ou regras de entrada. Recalcula apenas
    o resultado financeiro hipotético para diferentes payouts.
    """
    payout_scenarios = [0.80, 0.85, 0.87, 0.90]
    results = []
    errors = []

    for asset_id, asset_name in ASSET_BY_ID.items():
        try:
            one = get_history(asset_id, "1m", limit)
            five = get_history(asset_id, "5m", limit)
            if len(one) < 100 or len(five) < 100:
                results.append({
                    "asset": asset_name,
                    "status": "insufficient_history",
                    "candles": {"1m": len(one), "5m": len(five)},
                    "scenarios": [],
                })
                continue

            bt = run_backtest(
                candles_1m=one,
                candles_5m=five,
                asset=asset_name,
                payout=0.87,
                stake=stake,
            )
            overall = bt.get("statistics", {}).get("overall", {})
            oos = bt.get("chronological_validation", {}).get("out_of_sample", {}).get("overall", {})

            def make_scenarios(stats):
                wins = int(stats.get("wins", 0))
                losses = int(stats.get("losses", 0))
                ties = int(stats.get("ties", 0))
                decided = wins + losses
                accuracy = (wins / decided * 100) if decided else 0.0
                rows = []
                for payout in payout_scenarios:
                    net = wins * stake * payout - losses * stake
                    gross_wins = wins * stake * payout
                    gross_losses = losses * stake
                    rows.append({
                        "payout": payout,
                        "break_even_accuracy_percent": round(100 / (1 + payout), 2),
                        "total_trades": wins + losses + ties,
                        "wins": wins,
                        "losses": losses,
                        "ties": ties,
                        "accuracy_percent": round(accuracy, 2),
                        "net_profit": round(net, 2),
                        "profit_factor": round(gross_wins / gross_losses, 3) if gross_losses else (None if gross_wins == 0 else None),
                        "above_break_even": accuracy > (100 / (1 + payout)),
                    })
                return rows

            results.append({
                "asset": asset_name,
                "status": "ok",
                "candles": {"1m": len(one), "5m": len(five)},
                "overall": make_scenarios(overall),
                "out_of_sample": make_scenarios(oos),
                "out_of_sample_trades": int(oos.get("total_trades", 0)),
            })
        except Exception as exc:
            logger.exception("Falha no laboratório de payout para %s", asset_name)
            errors.append({"asset": asset_name, "error": type(exc).__name__})
            results.append({"asset": asset_name, "status": "error", "scenarios": []})

    return {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "data_source": "Railway SQLite /data/market_history.db",
        "stake": stake,
        "payout_scenarios": payout_scenarios,
        "assets": results,
        "errors": errors,
        "execution_enabled": False,
        "method": "Sensibilidade financeira aplicada aos mesmos sinais históricos; não representa otimização de indicadores.",
        "warning": "Payouts são cenários hipotéticos. O payout efetivamente oferecido pela corretora pode variar. Não são estimativas de retorno futuro.",
    }


@app.get("/api/analytics/strategy-comparison")
def analytics_strategy_comparison(
    payout: float = Query(default=0.87, gt=0, le=1),
    stake: float = Query(default=10.0, gt=0),
    limit: int = Query(default=100000, ge=100, le=100000),
):
    """Compara estratégia A e B com os mesmos candles do banco histórico."""
    assets = []
    errors = []
    for asset_id, asset_name in ASSET_BY_ID.items():
        try:
            one = get_history(asset_id, "1m", limit)
            five = get_history(asset_id, "5m", limit)
            if len(one) < 100 or len(five) < 100:
                assets.append({
                    "asset_id": asset_id, "asset": asset_name,
                    "status": "insufficient_history",
                    "candles": {"1m": len(one), "5m": len(five)},
                    "message": "Histórico insuficiente: mínimo de 100 candles por período.",
                })
                continue
            comparison = run_backtest_comparison(one, five, asset_name, payout, stake)
            comparison.update({
                "asset_id": asset_id, "status": "ok",
                "candles": {"1m": len(one), "5m": len(five)},
                "first_1m_utc": _timestamp_to_datetime(one[0]["timestamp"]).isoformat(),
                "last_1m_utc": _timestamp_to_datetime(one[-1]["timestamp"]).isoformat(),
            })
            assets.append(comparison)
        except Exception as exc:
            logger.exception("Falha na comparação A/B de %s.", asset_name)
            errors.append({"asset": asset_name, "error": type(exc).__name__})
            assets.append({"asset_id": asset_id, "asset": asset_name, "status": "error",
                           "message": "Não foi possível comparar as estratégias."})
    return {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "data_source": "Railway SQLite /data/market_history.db",
        "parameters": {"payout": payout, "stake": stake, "expiry_minutes": SUGGESTED_EXPIRY_MINUTES,
                       "limit_per_timeframe": limit, "development_percent": 70, "oos_percent": 30},
        "assets": assets, "errors": errors, "execution_enabled": False,
        "disclaimer": "Comparação experimental. A estratégia A permanece inalterada. B é uma hipótese de filtro e precisa de validação fora da amostra e em dados futuros.",
    }


@app.get("/dashboard", response_class=HTMLResponse)
def monitoring_dashboard_page():
    """Painel web simples, com atualização automática a cada 60 segundos."""
    return HTMLResponse(content=DASHBOARD_HTML)


DASHBOARD_HTML = r"""<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>IA Trader — Monitoramento</title>
<style>
:root{color-scheme:dark;--bg:#0b1020;--panel:#151d31;--line:#293650;--text:#edf2ff;--muted:#9eabc4;--green:#35c98a;--yellow:#f5bd4f;--red:#ff6b75;--blue:#76a9ff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px system-ui,Segoe UI,Arial}
main{max-width:1150px;margin:auto;padding:28px 18px 48px}.top{display:flex;justify-content:space-between;gap:16px;align-items:center;flex-wrap:wrap}
h1{font-size:25px;margin:0 0 5px}.muted{color:var(--muted)}.small{font-size:12px}
.pill{padding:6px 11px;border-radius:20px;background:#20314a;color:var(--blue);font-size:12px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px;margin:22px 0}
.card{background:var(--panel);border:1px solid var(--line);border-radius:13px;padding:16px}
.k{font-size:12px;color:var(--muted)}.v{font-size:25px;font-weight:700;margin-top:6px}
h2{font-size:17px;margin:26px 0 12px}.series{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px}
.head{display:flex;justify-content:space-between;align-items:center;gap:8px;font-weight:650}
.state{font-size:11px;border-radius:20px;padding:4px 8px}.healthy{background:#153d32;color:var(--green)}.stale{background:#49391d;color:var(--yellow)}.missing{background:#4a2028;color:var(--red)}
.meta{display:flex;justify-content:space-between;gap:8px;margin-top:12px;font-size:12px;color:var(--muted)}
.alert{border-left:3px solid var(--yellow);padding:10px 12px;background:#2a251b;border-radius:5px;margin:8px 0;font-size:13px}
.alert.critical{border-color:var(--red);background:#321d26}
.barrow{display:grid;grid-template-columns:100px 1fr 70px;gap:10px;align-items:center;margin:9px 0;font-size:12px}
.bar{height:9px;border-radius:8px;background:#26334b;overflow:hidden}.bar span{display:block;height:100%;background:var(--blue)}
button{background:#263956;color:var(--text);border:1px solid #405474;border-radius:8px;padding:8px 12px;cursor:pointer}
.analytics-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px}
.metric-row{display:flex;justify-content:space-between;gap:12px;margin:8px 0;font-size:13px}
.metric-row strong{font-variant-numeric:tabular-nums}
.direction{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:12px}
.direction .mini{background:#10182a;border:1px solid var(--line);border-radius:9px;padding:10px}
.direction .mini b{display:block;margin-bottom:5px}
.analytics-note{padding:12px;border-radius:9px;background:#1c2940;color:var(--muted);font-size:12px;margin-top:12px}
.validation-box{margin-top:12px;padding:10px;border:1px solid var(--line);border-radius:9px;background:#10182a}
.validation-box h3{font-size:13px;margin:0 0 8px}.validation-box .muted{font-size:11px}
.audit-line{font-size:11px;color:var(--muted);margin-top:8px;line-height:1.5}
.lab-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:12px}
.lab-table{width:100%;border-collapse:collapse;font-size:12px;margin-top:8px}
.lab-table th,.lab-table td{padding:7px 5px;border-bottom:1px solid var(--line);text-align:right}
.lab-table th:first-child,.lab-table td:first-child{text-align:left}
.lab-table th{color:var(--muted);font-weight:600}
.lab-subtitle{font-size:12px;color:var(--muted);margin:8px 0 4px}
.stability-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:12px}
.stability-table{width:100%;border-collapse:collapse;font-size:12px;margin-top:8px}
.stability-table th,.stability-table td{padding:7px 5px;border-bottom:1px solid var(--line);text-align:right}
.stability-table th:first-child,.stability-table td:first-child{text-align:left}


footer{margin-top:25px;color:var(--muted);font-size:12px}
</style>
</head>
<body><main>
<div class="top"><div><h1>IA Trader IQ Option</h1><div class="muted">Centro de monitoramento da coleta histórica</div></div><div><span class="pill" id="refresh">Atualizando...</span> <button onclick="load()">Atualizar agora</button></div></div>
<div class="grid" id="summary">
<div class="card"><div class="k">API</div><div class="v">Carregando</div></div>
<div class="card"><div class="k">Coletor</div><div class="v">Carregando</div></div>
<div class="card"><div class="k">Candles armazenados</div><div class="v">—</div></div>
<div class="card"><div class="k">Banco SQLite</div><div class="v">—</div></div>
</div>
<h2>Séries monitoradas</h2><div class="series" id="series"></div>
<h2>Alertas</h2><div id="alerts" class="muted">Carregando...</div>
<h2>Atividade de coleta — últimos 7 dias</h2><div class="card" id="daily">Carregando...</div>

<h2>Inteligência analítica — backtest do banco histórico</h2>
<div class="top"><div class="muted small">Resultados recalculados a partir dos candles armazenados. Teste cronológico separado; horários em UTC.</div><button onclick="loadAnalytics()">Atualizar análise</button></div>
<div id="analytics" class="analytics-grid"><div class="card">Carregando análise histórica...</div></div>
<h2>Comparação de estratégias — A × B</h2>
<div class="muted small">A = estratégia original. B = mesma base, com RSI 1m entre 40 e 60 e 4/4 confirmações. Comparação nos mesmos candles e no mesmo teste OOS.</div>
<div class="top"><div class="muted small">Amostra de teste: 30% finais, separada cronologicamente.</div><button onclick="loadStrategyComparison()">Comparar A × B</button></div>
<div id="strategyComparison" class="analytics-grid"><div class="card">Aguardando comparação A/B...</div></div>
<div class="analytics-note" id="strategyComparisonNote">Nenhuma estratégia executa ordens. Não selecionar vencedora por amostra pequena.</div>
<h2>Diagnóstico das condições associadas aos resultados</h2>
<div class="muted small">Agrupamentos descritivos dos sinais concluídos. Não demonstram causalidade nem alteram a estratégia.</div>
<div id="diagnostics" class="analytics-grid"><div class="card">Aguardando diagnóstico...</div></div>
<h2>Desempenho agregado por horário (UTC)</h2>
<div class="card" id="hours">Aguardando análise...</div>
<h2>Laboratório de condições operacionais</h2>
<div class="muted small">Filtros predefinidos aplicados aos mesmos sinais históricos. O bloco OOS permanece separado e não é usado para escolher condições.</div>
<div id="conditionLab" class="lab-grid"><div class="card">Aguardando laboratório...</div></div>
<div class="analytics-note" id="conditionLabNote">Nenhum filtro altera a estratégia ou executa operações.</div>
<h2>Laboratório de estabilidade temporal</h2>
<div class="muted small">Resultados agrupados por semana ISO UTC e dia da semana. Sequências e drawdown são descritivos; períodos pequenos não devem orientar decisões.</div>
<div id="temporalStability" class="stability-grid"><div class="card">Aguardando análise temporal...</div></div>
<div class="analytics-note" id="temporalStabilityNote">Aguardando dados suficientes.</div>
<div class="analytics-note" id="analyticsNote">A análise é retrospectiva e experimental. Não executa operações nem garante desempenho futuro.</div>

<h2>Laboratório de robustez — sensibilidade ao payout</h2>
<div class="top"><div class="muted small">Os mesmos sinais são recalculados com payouts hipotéticos de 80%, 85%, 87% e 90%. Os indicadores e as entradas permanecem inalterados.</div><button onclick="loadLab()">Executar laboratório</button></div>
<div id="lab" class="lab-grid"><div class="card">Aguardando laboratório...</div></div>
<div class="analytics-note" id="labNote">Este teste não escolhe indicadores vencedores. Serve apenas para medir quanto o resultado depende do payout.</div>
<footer id="updated">A atualização automática ocorre a cada 60 segundos. Somente leitura; nenhuma ordem é executada.</footer>
</main>
<script>
const fmtDate=v=>v?new Date(v).toLocaleString('pt-BR'):'—';
const age=v=>{if(v<60)return v+' s';if(v<3600)return Math.floor(v/60)+' min';return (v/3600).toFixed(1)+' h'};
function card(k,v,sub=''){return `<div class="card"><div class="k">${k}</div><div class="v">${v}</div><div class="muted small">${sub}</div></div>`}
async function load(){
 const label=document.getElementById('refresh');label.textContent='Consultando...';
 try{
  const r=await fetch('/api/monitoring/dashboard',{cache:'no-store'});if(!r.ok)throw new Error('HTTP '+r.status);
  const d=await r.json();
  document.getElementById('summary').innerHTML=
   card('API','<span style="color:var(--green)">ONLINE</span>','Versão '+d.version)+
   card('Coletor',d.collector.running?'<span style="color:var(--green)">ATIVO</span>':'<span style="color:var(--red)">PARADO</span>',d.collector.enabled?'Coleta habilitada':'Coleta desabilitada')+
   card('Candles armazenados',d.database.total_candles.toLocaleString('pt-BR'),d.database.series_healthy+'/'+d.database.series_expected+' séries saudáveis')+
   card('Banco SQLite',d.database.size_mb+' MB',d.database.path);
  document.getElementById('series').innerHTML=d.series.map(x=>`<div class="card"><div class="head">${x.asset} · ${x.timeframe}<span class="state ${x.health}">${x.health==='healthy'?'SAUDÁVEL':'ATRASADA'}</span></div><div class="v">${Number(x.candles).toLocaleString('pt-BR')}</div><div class="meta"><span>Último candle</span><span>${fmtDate(x.last_candle_utc)}</span></div><div class="meta"><span>Atualizado há</span><span>${age(x.age_seconds)}</span></div></div>`).join('');
  const alerts=document.getElementById('alerts');
  alerts.innerHTML=d.alerts.length?d.alerts.map(a=>`<div class="alert ${a.level==='critical'?'critical':''}">${a.message}</div>`).join(''):'<div class="pill" style="color:var(--green)">Nenhum alerta. Coleta dentro dos limites.</div>';
  const daily=document.getElementById('daily'), max=Math.max(1,...d.daily_collection.map(x=>x.candles_processed));
  daily.innerHTML=d.daily_collection.length?d.daily_collection.map(x=>`<div class="barrow"><span>${x.date}</span><div class="bar"><span style="width:${100*x.candles_processed/max}%"></span></div><span>${Number(x.candles_processed).toLocaleString('pt-BR')}</span></div>`).join(''):'Ainda não há execuções suficientes para o gráfico.';
  document.getElementById('updated').textContent='Última atualização: '+fmtDate(d.checked_at_utc)+' · Atualização automática a cada 60 segundos · Somente leitura.';
  label.textContent='Atualização automática: 60 s';
 }catch(e){label.textContent='Falha ao atualizar';document.getElementById('alerts').innerHTML='<div class="alert critical">Não foi possível consultar o painel: '+e.message+'</div>';}
}

function money(v){return 'R$ '+Number(v||0).toFixed(2).replace('.',',')}
function metric(label,value){return `<div class="metric-row"><span>${label}</span><strong>${value}</strong></div>`}
async function loadAnalytics(){
 const box=document.getElementById('analytics');box.innerHTML='<div class="card">Calculando backtests...</div>';
 try{
  const r=await fetch('/api/analytics/summary',{cache:'no-store'});if(!r.ok)throw new Error('HTTP '+r.status);
  const d=await r.json();
  box.innerHTML=d.assets.map(a=>{
   if(a.status!=='ok')return `<div class="card"><div class="head">${a.asset}<span class="state stale">SEM DADOS</span></div><p class="muted small">${a.message||'Falha ao calcular.'}</p></div>`;
   const o=a.overall,c=a.directions.CALL,p=a.directions.PUT;
   const pf=o.profit_factor===null||o.profit_factor===undefined?'—':Number(o.profit_factor).toFixed(3);
   return `<div class="card"><div class="head">${a.asset}<span class="state ${o.net_profit>=0?'healthy':'stale'}">${o.net_profit>=0?'POSITIVO':'NEGATIVO'}</span></div>
    <div class="v">${money(o.net_profit)}</div>
    ${metric('Operações',o.total_trades)}${metric('Taxa de acerto',Number(o.accuracy_percent).toFixed(2)+'%')}
    ${metric('Profit Factor',pf)}${metric('Drawdown máximo',money(o.max_drawdown))}
    <div class="direction">
     <div class="mini"><b>CALL</b>${metric('Operações',c.total_trades)}${metric('Acerto',Number(c.accuracy_percent).toFixed(1)+'%')}${metric('Resultado',money(c.net_profit))}</div>
     <div class="mini"><b>PUT</b>${metric('Operações',p.total_trades)}${metric('Acerto',Number(p.accuracy_percent).toFixed(1)+'%')}${metric('Resultado',money(p.net_profit))}</div>
    </div>
    <div class="validation-box"><h3>Teste cronológico — ${a.validation.validation_sample_percent}% finais</h3>
      ${metric('Operações fora da amostra',a.validation.out_of_sample_trade_count)}
      ${metric('Acerto no teste',Number(a.validation.out_of_sample.accuracy_percent||0).toFixed(2)+'%')}
      ${metric('Resultado no teste',money(a.validation.out_of_sample.net_profit))}
      ${metric('Profit Factor no teste',a.validation.out_of_sample.profit_factor==null?'—':Number(a.validation.out_of_sample.profit_factor).toFixed(3))}
      <div class="muted">Desenvolvimento: ${a.validation.development.total_trades||0} operações · Teste: ${a.validation.quality==='amostra_minima_atingida'?'30 ou mais operações':'amostra ainda pequena'}</div>
    </div>
    <div class="audit-line">Candles: ${Number(a.candles['1m']).toLocaleString('pt-BR')} de 1m · ${Number(a.candles['5m']).toLocaleString('pt-BR')} de 5m<br>Período 1m: ${fmtDate(a.data_quality.first_1m_utc)} até ${fmtDate(a.data_quality.last_1m_utc)} (${a.data_quality.span_1m_hours} h)<br>Lacunas: ${a.data_quality.one_minute_gaps_detected||0} em 1m · ${a.data_quality.five_minute_gaps_detected||0} em 5m</div></div>`;
  }).join('');
  const hours=d.combined_hours_utc||[],max=Math.max(1,...hours.map(x=>Math.abs(x.net_profit)));
  document.getElementById('hours').innerHTML=hours.length?hours.map(x=>`<div class="barrow"><span>${x.hour_utc}</span><div class="bar"><span style="width:${Math.max(2,100*Math.abs(x.net_profit)/max)}%;background:${x.net_profit>=0?'var(--green)':'var(--red)'}"></span></div><span>${money(x.net_profit)}</span></div>`).join(''):'Ainda não há operações suficientes para agrupar por horário.';
  const diagnosticBox=document.getElementById('diagnostics');
  const diagnosticLabels={direction:'Direção',trend_5m:'Tendência 5m',rsi_band_1m:'Faixa de RSI 1m',volatility_1m:'Volatilidade 1m',consolidation_1m:'Consolidação 1m',confirmations_1m:'Confirmações 1m'};
  const diagnosticCards=[];
  d.assets.filter(a=>a.status==='ok').forEach(a=>{
   Object.entries(a.diagnostics||{}).forEach(([dimension,rows])=>{
    if(!rows||!rows.length)return;
    const body=rows.map(x=>`<tr><td>${x.group}</td><td>${x.trades}</td><td>${Number(x.accuracy_percent).toFixed(1)}%</td><td style="color:${x.net_profit>=0?'var(--green)':'var(--red)'}">${money(x.net_profit)}</td></tr>`).join('');
    diagnosticCards.push(`<div class="card"><div class="head">${a.asset} · ${diagnosticLabels[dimension]||dimension}</div><table class="lab-table"><thead><tr><th>Grupo</th><th>Ops.</th><th>Acerto</th><th>Resultado</th></tr></thead><tbody>${body}</tbody></table></div>`);
   });
  });
  diagnosticBox.innerHTML=diagnosticCards.length?diagnosticCards.join(''):'Ainda não há operações concluídas suficientes para o diagnóstico.';
  const conditionCards=[];
  d.assets.filter(a=>a.status==='ok').forEach(a=>{
   const candidates=(a.condition_lab||{}).candidates||[];
   if(!candidates.length)return;
   const rows=candidates.map(c=>{
    const dev=c.development||{},oos=c.out_of_sample||{};
    const state=c.status==='amostra_minima_atingida'?'AMOSTRA MÍNIMA':(c.status==='aguardando_amostra_oos'?'AGUARDANDO OOS':'AMOSTRA INSUFICIENTE');
    return `<tr><td>${c.condition}</td><td>${dev.total_trades||0}</td><td>${Number(dev.accuracy_percent||0).toFixed(1)}%</td><td>${money(dev.net_profit)}</td><td>${oos.total_trades||0}</td><td>${Number(oos.accuracy_percent||0).toFixed(1)}%</td><td style="color:${oos.net_profit>=0?'var(--green)':'var(--red)'}">${money(oos.net_profit)}</td><td>${state}</td></tr>`;
   }).join('');
   conditionCards.push(`<div class="card"><div class="head">${a.asset}</div><table class="lab-table"><thead><tr><th>Condição</th><th>Dev. ops.</th><th>Dev. acerto</th><th>Dev. resultado</th><th>OOS ops.</th><th>OOS acerto</th><th>OOS resultado</th><th>Status</th></tr></thead><tbody>${rows}</tbody></table></div>`);
  });
  document.getElementById('conditionLab').innerHTML=conditionCards.length?conditionCards.join(''):'Ainda não há dados suficientes para avaliar as condições.';
  document.getElementById('conditionLabNote').textContent='Filtros fixos, sem otimização automática. A amostra OOS é apenas validação; resultados positivos isolados não comprovam vantagem. '+fmtDate(d.generated_at_utc)+'.';
  const stabilityCards=[];
  d.assets.filter(a=>a.status==='ok').forEach(a=>{
   const t=a.temporal_stability||{};
   const weekly=t.weekly||[], weekdays=t.weekdays||[], streak=t.streaks||{};
   const weeklyRows=weekly.map(x=>`<tr><td>${x.period}</td><td>${x.total_trades}</td><td>${Number(x.accuracy_percent||0).toFixed(1)}%</td><td style="color:${x.net_profit>=0?'var(--green)':'var(--red)'}">${money(x.net_profit)}</td><td>${x.profit_factor==null?'—':Number(x.profit_factor).toFixed(2)}</td><td>${money(x.max_drawdown)}</td><td>${x.sample_status==='amostra_minima'?'MÍN.':'PEQUENA'}</td></tr>`).join('');
   const weekdayRows=weekdays.map(x=>`<tr><td>${x.period}</td><td>${x.total_trades}</td><td>${Number(x.accuracy_percent||0).toFixed(1)}%</td><td style="color:${x.net_profit>=0?'var(--green)':'var(--red)'}">${money(x.net_profit)}</td><td>${x.profit_factor==null?'—':Number(x.profit_factor).toFixed(2)}</td></tr>`).join('');
   stabilityCards.push(`<div class="card"><div class="head">${a.asset} · Resumo temporal</div>${metric('Semanas observadas',t.weeks_observed||0)}${metric('Semanas positivas',`${t.profitable_weeks||0} (${Number(t.profitable_weeks_percent||0).toFixed(1)}%)`)}${metric('Semanas negativas',t.losing_weeks||0)}${metric('Drawdown máximo geral',money(t.overall_max_drawdown))}<div class="validation-box"><b>Sequências</b>${metric('Maior sequência de vitórias',streak.max_consecutive_wins||0)}${metric('Maior sequência de derrotas',streak.max_consecutive_losses||0)}${metric('Sequência atual',`${streak.current_streak_type||'—'} · ${streak.current_streak_length||0}`)}</div><div class="lab-subtitle">Desempenho semanal (UTC)</div><table class="stability-table"><thead><tr><th>Semana</th><th>Ops.</th><th>Acerto</th><th>Resultado</th><th>PF</th><th>DD</th><th>Amostra</th></tr></thead><tbody>${weeklyRows||'<tr><td colspan="7">Sem operações.</td></tr>'}</tbody></table><div class="lab-subtitle">Desempenho por dia da semana (UTC)</div><table class="stability-table"><thead><tr><th>Dia</th><th>Ops.</th><th>Acerto</th><th>Resultado</th><th>PF</th></tr></thead><tbody>${weekdayRows||'<tr><td colspan="5">Sem operações.</td></tr>'}</tbody></table></div>`);
  });
  document.getElementById('temporalStability').innerHTML=stabilityCards.length?stabilityCards.join(''):'Ainda não há dados suficientes para a análise temporal.';
  document.getElementById('temporalStabilityNote').textContent='Agrupamento retrospectivo; semanas com menos de 20 operações são marcadas como amostra pequena. Não demonstra causalidade nem prevê resultados. '+fmtDate(d.generated_at_utc)+'.';
  document.getElementById('analyticsNote').textContent=d.disclaimer+' Última análise: '+fmtDate(d.generated_at_utc)+'.';
 }catch(e){box.innerHTML='<div class="alert critical">Falha ao calcular análise: '+e.message+'</div>';}
}

async function loadStrategyComparison(){
 const box=document.getElementById('strategyComparison');box.innerHTML='<div class="card">Comparando A e B nos mesmos dados...</div>';
 try{
  const r=await fetch('/api/analytics/strategy-comparison',{cache:'no-store'});if(!r.ok)throw new Error('HTTP '+r.status);
  const d=await r.json();
  box.innerHTML=d.assets.map(a=>{
   if(a.status!=='ok')return `<div class="card"><div class="head">${a.asset}<span class="state stale">SEM DADOS</span></div><p class="muted small">${a.message||'Falha na comparação.'}</p></div>`;
   const render=(label,s)=>{const o=s.overall||{},v=s.out_of_sample||{};return `<div class="mini"><b>${label}</b>${metric('Operações',o.total_trades||0)}${metric('Acerto geral',Number(o.accuracy_percent||0).toFixed(2)+'%')}${metric('Resultado geral',money(o.net_profit))}${metric('Profit Factor',o.profit_factor==null?'—':Number(o.profit_factor).toFixed(3))}<hr style="border-color:var(--line)">${metric('Operações OOS',v.total_trades||0)}${metric('Acerto OOS',Number(v.accuracy_percent||0).toFixed(2)+'%')}${metric('Resultado OOS',money(v.net_profit))}${metric('Profit Factor OOS',v.profit_factor==null?'—':Number(v.profit_factor).toFixed(3))}<div class="audit-line">Filtros extras que bloquearam entradas: ${s.blocked_by_extra_filters||0}<br>Status OOS: ${s.validation_quality}</div></div>`};
   const delta=a.difference_b_minus_a;
   return `<div class="card"><div class="head">${a.asset}<span class="state stale">EXPERIMENTAL</span></div><div class="direction">${render('ESTRATÉGIA A',a.strategy_a)}${render('ESTRATÉGIA B',a.strategy_b)}</div><div class="validation-box"><b>Diferença B − A</b>${metric('Operações',delta.trades)}${metric('Resultado geral',money(delta.overall_net_profit))}${metric('Acerto geral',delta.overall_accuracy_percentage_points.toFixed(2)+' p.p.')}${metric('Resultado OOS',money(delta.oos_net_profit))}${metric('Acerto OOS',delta.oos_accuracy_percentage_points.toFixed(2)+' p.p.')}</div><div class="audit-line">${a.method}<br>Candles: ${a.candles['1m']} de 1m · ${a.candles['5m']} de 5m<br>Período: ${fmtDate(a.first_1m_utc)} até ${fmtDate(a.last_1m_utc)}</div></div>`;
  }).join('');
  document.getElementById('strategyComparisonNote').textContent=d.disclaimer+' Atualizado: '+fmtDate(d.generated_at_utc)+'.';
 }catch(e){box.innerHTML='<div class="alert critical">Falha na comparação: '+e.message+'</div>'; }
}

async function loadLab(){
 const box=document.getElementById('lab');box.innerHTML='<div class="card">Executando cenários financeiros...</div>';
 try{
  const r=await fetch('/api/lab/payout-sensitivity',{cache:'no-store'});if(!r.ok)throw new Error('HTTP '+r.status);
  const d=await r.json();
  box.innerHTML=d.assets.map(a=>{
   if(a.status!=='ok')return `<div class="card"><b>${a.asset}</b><p class="muted small">Histórico insuficiente ou erro no cálculo.</p></div>`;
   const table=(rows)=>`<table class="lab-table"><thead><tr><th>Payout</th><th>Equilíbrio</th><th>Acerto</th><th>Resultado</th></tr></thead><tbody>${rows.map(x=>`<tr><td>${(x.payout*100).toFixed(0)}%</td><td>${x.break_even_accuracy_percent.toFixed(2)}%</td><td>${x.accuracy_percent.toFixed(2)}%</td><td style="color:${x.net_profit>=0?'var(--green)':'var(--red)'}">${money(x.net_profit)}</td></tr>`).join('')}</tbody></table>`;
   return `<div class="card"><div class="head">${a.asset}<span class="state ${a.out_of_sample_trades>=30?'healthy':'stale'}">${a.out_of_sample_trades} TESTES OOS</span></div><div class="lab-subtitle">Histórico completo</div>${table(a.overall)}<div class="lab-subtitle">Fora da amostra — 30% finais</div>${table(a.out_of_sample)}</div>`;
  }).join('');
  document.getElementById('labNote').textContent=d.method+' '+d.warning+' Última execução: '+fmtDate(d.generated_at_utc)+'.';
 }catch(e){box.innerHTML='<div class="alert critical">Falha no laboratório: '+e.message+'</div>';}
}
load();setInterval(load,60000);loadAnalytics();setInterval(loadAnalytics,300000);loadStrategyComparison();setInterval(loadStrategyComparison,300000);loadLab();setInterval(loadLab,900000);


</script></body></html>"""




@app.get("/api/assets")
async def assets():
    result = await get_iqoption_assets()

    if not result.get("success"):
        raise HTTPException(
            status_code=502,
            detail={
                "message": "Não foi possível consultar os ativos.",
                "error": result.get("error"),
            },
        )

    return result


@app.get("/api/candles")
async def candles(
    asset_id: int = Query(gt=0),
    timeframe: Literal["1m", "5m"] = "1m",
    count: int = Query(
        default=100,
        ge=50,
        le=1000,
    ),
):
    """Consulta candles históricos na IQ Option."""

    try:
        return await get_iqoption_candles(
            asset_id=asset_id,
            timeframe=timeframe,
            count=count,
        )

    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc

    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "message": (
                    "Falha na consulta de candles da IQ Option."
                ),
                "error": type(exc).__name__,
            },
        ) from exc


@app.get("/api/market-signal")
async def market_signal(
    asset_id: int = Query(gt=0),
    count: int = Query(
        default=100,
        ge=50,
        le=500,
    ),
):
    """
    Usa 5m para confirmar tendência e 1m para confirmar entrada.
    Não executa operações.
    """

    asset = ASSET_BY_ID.get(asset_id)

    if asset is None:
        raise HTTPException(
            status_code=400,
            detail=(
                "Ativo não reconhecido. Utilize: "
                "76 (EUR/USD), 81 (GBP/USD), 85 (USD/JPY)."
            ),
        )

    try:
        analysis_1m, candles_1m = await fetch_and_analyze(
            asset_id,
            asset,
            "1m",
            count,
        )

        analysis_5m, candles_5m = await fetch_and_analyze(
            asset_id,
            asset,
            "5m",
            count,
        )

        # Direção técnica independente do sinal operacional.
        trend_5m = classify_trend(analysis_5m)

        # Sinais operacionais de cada período.
        trend_signal_5m = str(
            analysis_5m.get("signal", "WAIT")
        ).strip().upper()

        entry_signal_1m = str(
            analysis_1m.get("signal", "WAIT")
        ).strip().upper()

        # A confirmação de 5m exige direção e sinal alinhados.
        trend_confirmed_5m = (
            (
                trend_5m == "ALTA"
                and trend_signal_5m == "CALL"
            )
            or
            (
                trend_5m == "BAIXA"
                and trend_signal_5m == "PUT"
            )
        )

        # Decisão final: os dois períodos precisam concordar.
        if (
            trend_confirmed_5m
            and trend_5m == "ALTA"
            and entry_signal_1m == "CALL"
        ):
            final_signal = "CALL"
            reason = (
                "CALL confirmado: direção técnica de alta, "
                "confirmação operacional em 5m e entrada CALL em 1m."
            )

        elif (
            trend_confirmed_5m
            and trend_5m == "BAIXA"
            and entry_signal_1m == "PUT"
        ):
            final_signal = "PUT"
            reason = (
                "PUT confirmado: direção técnica de baixa, "
                "confirmação operacional em 5m e entrada PUT em 1m."
            )

        else:
            final_signal = "WAIT"

            if trend_5m == "INDEFINIDA":
                reason = (
                    "Direção técnica de 5m indefinida. "
                    "Aguardar melhores condições."
                )

            elif not trend_confirmed_5m:
                reason = (
                    f"Direção técnica de 5m: {trend_5m}, "
                    f"mas o sinal operacional de 5m é "
                    f"{trend_signal_5m}. Confirmação insuficiente."
                )

            elif entry_signal_1m != trend_signal_5m:
                reason = (
                    "Os sinais operacionais de 1m e 5m "
                    "estão divergentes. Aguardar alinhamento."
                )

            else:
                reason = (
                    "Não existem confirmações suficientes "
                    "para liberar uma entrada."
                )

        monitor_record = {
            "registered": False,
            "reason": (
                "Somente sinais CALL/PUT em candles 1m e 5m "
                "já fechados são registrados."
            ),
        }

        if final_signal in ("CALL", "PUT"):
            signal_candle_dt = _timestamp_to_datetime(
                candles_1m[-1]["timestamp"]
            )

            trend_candle_dt = _timestamp_to_datetime(
                candles_5m[-1]["timestamp"]
            )

            now_utc = datetime.now(timezone.utc)

            one_minute_closed = (
                now_utc
                >= signal_candle_dt + timedelta(minutes=1)
            )

            five_minute_closed = (
                now_utc
                >= trend_candle_dt + timedelta(minutes=5)
            )

            if one_minute_closed and five_minute_closed:
                saved = register_signal(
                    asset_id=asset_id,
                    asset=asset,
                    direction=final_signal,
                    signal_candle_at=signal_candle_dt,
                    entry_at=(
                        signal_candle_dt + timedelta(minutes=1)
                    ),
                    strategy=(
                        "dual_timeframe_confirmation_v0.9.1"
                    ),
                    observed_at=now_utc,
                )

                monitor_record = {
                    "registered": True,
                    "signal_id": saved["id"],
                    "created": saved["created"],
                    "result": saved["result"],
                    "entry_at": saved["entry_at"],
                    "expiry_at": saved["expiry_at"],
                    "note": (
                        "Registro teórico; nenhuma ordem foi executada."
                    ),
                }

            else:
                monitor_record["reason"] = (
                    "Sinal não registrado porque o último candle "
                    "de 1m ou 5m ainda pode estar aberto."
                )

        response = {
            "asset": asset,
            "asset_id": asset_id,
            "asset_name": f"{asset} OTC",
            "signal": final_signal,
            "suggested_expiry_minutes": (
                SUGGESTED_EXPIRY_MINUTES
            ),
            "strategy": (
                "dual_timeframe_confirmation_v0.9.1"
            ),
            "trend_5m": trend_5m,
            "trend_direction_5m": trend_5m,
            "trend_operational_signal_5m": trend_signal_5m,
            "trend_confirmed_5m": trend_confirmed_5m,
            "entry_signal_1m": entry_signal_1m,
            "analysis_1m": analysis_1m,
            "analysis_5m": analysis_5m,
            "candles_received": {
                "1m": len(candles_1m),
                "5m": len(candles_5m),
            },
            "last_candle_timestamp": {
                "1m": candles_1m[-1]["timestamp"],
                "5m": candles_5m[-1]["timestamp"],
            },
            "data_source": "IQ Option MCP",
            "execution_enabled": False,
            "reason": reason,
            "monitor": monitor_record,
            "warning": (
                "Sinal experimental. Não é garantia de lucro. "
                "A expiração sugerida não foi validada por backtest. "
                "Teste em conta demo antes de qualquer decisão."
            ),
        }

        return response

    except HTTPException:
        raise

    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc

    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "message": (
                    "Não foi possível gerar o sinal de mercado."
                ),
                "error": type(exc).__name__,
            },
        ) from exc


@app.get("/api/backtest")
async def backtest(
    asset_id: int = Query(gt=0),
    count: int = Query(
        default=1000,
        ge=100,
        le=1000,
    ),
    payout: float = Query(
        default=0.87,
        gt=0,
        le=1,
    ),
    stake: float = Query(
        default=10.0,
        gt=0,
    ),
):
    """
    Executa backtest histórico em memória.
    Não executa operações na corretora.
    """

    asset = ASSET_BY_ID.get(asset_id)

    if asset is None:
        raise HTTPException(
            status_code=400,
            detail=(
                "Ativo não reconhecido. Utilize: "
                "76 (EUR/USD), 81 (GBP/USD), 85 (USD/JPY)."
            ),
        )

    try:
        data_1m = await get_iqoption_candles(
            asset_id=asset_id,
            timeframe="1m",
            count=count,
        )

        data_5m = await get_iqoption_candles(
            asset_id=asset_id,
            timeframe="5m",
            count=count,
        )

        if (
            not data_1m.get("success")
            or not data_5m.get("success")
        ):
            raise HTTPException(
                status_code=502,
                detail=(
                    "Não foi possível obter os candles históricos."
                ),
            )

        normalized_1m = normalize_market_candles(
            data_1m.get("candles")
        )

        normalized_5m = normalize_market_candles(
            data_5m.get("candles")
        )

        result = run_backtest(
            candles_1m=normalized_1m,
            candles_5m=normalized_5m,
            asset=asset,
            payout=payout,
            stake=stake,
        )

        result["asset_id"] = asset_id

        result["candles_received"] = {
            "1m": len(normalized_1m),
            "5m": len(normalized_5m),
        }

        result["data_source"] = "IQ Option MCP"
        result["execution_enabled"] = False

        return result

    except HTTPException:
        raise

    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc

    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "message": "Falha ao executar backtest.",
                "error": type(exc).__name__,
            },
        ) from exc




def _epoch(candle: dict) -> float:
    return _timestamp_to_datetime(candle["timestamp"]).timestamp()


def _backtest_result(
    candles_1m: list[dict],
    candles_5m: list[dict],
    asset: str,
    asset_id: int,
    payout: float,
    stake: float,
    source: str,
) -> dict:
    result = run_backtest(
        candles_1m=candles_1m,
        candles_5m=candles_5m,
        asset=asset,
        payout=payout,
        stake=stake,
    )
    result.update({
        "asset_id": asset_id,
        "asset": asset,
        "data_source": source,
        "candles_received": {
            "1m": len(candles_1m),
            "5m": len(candles_5m),
        },
        "execution_enabled": False,
    })
    return result


def _filter_range(candles: list[dict], start_ts: float, end_ts: float) -> list[dict]:
    return [
        candle for candle in candles
        if start_ts <= _epoch(candle) <= end_ts
    ]


def _candle_map(candles: list[dict]) -> dict[float, dict]:
    return {_epoch(candle): candle for candle in candles}


def _compare_candle_sets(iq_candles: list[dict], db_candles: list[dict]) -> dict:
    iq_map = _candle_map(iq_candles)
    db_map = _candle_map(db_candles)
    common = sorted(set(iq_map) & set(db_map))
    mismatches = 0
    for ts in common:
        left, right = iq_map[ts], db_map[ts]
        if any(
            abs(float(left[key]) - float(right[key])) > 1e-8
            for key in ("open", "high", "low", "close")
        ):
            mismatches += 1
    return {
        "iqoption_candles": len(iq_map),
        "historical_database_candles": len(db_map),
        "common_timestamps": len(common),
        "mismatched_common_candles": mismatches,
        "matching_common_candles": len(common) - mismatches,
    }


def _validate_backtest_asset(asset_id: int) -> str:
    asset = ASSET_BY_ID.get(asset_id)
    if asset is None:
        raise HTTPException(
            status_code=400,
            detail="Ativo não reconhecido. Utilize 76, 81 ou 85.",
        )
    return asset


def _backtest_parameters(payout: float, stake: float) -> tuple[float, float]:
    if not 0 < payout <= 1:
        raise HTTPException(status_code=422, detail="payout deve ser > 0 e <= 1.")
    if stake <= 0:
        raise HTTPException(status_code=422, detail="stake deve ser maior que zero.")
    return payout, stake


@app.get("/api/backtest/iqoption")
async def backtest_iqoption(
    asset_id: int = Query(gt=0),
    count: int = Query(default=1000, ge=100, le=1000),
    payout: float = Query(default=0.87, gt=0, le=1),
    stake: float = Query(default=10.0, gt=0),
):
    """Backtest usando candles consultados diretamente na IQ Option MCP."""
    asset = _validate_backtest_asset(asset_id)
    try:
        raw_1m = await get_iqoption_candles(asset_id, "1m", count)
        raw_5m = await get_iqoption_candles(asset_id, "5m", count)
        if not raw_1m.get("success") or not raw_5m.get("success"):
            raise RuntimeError("Consulta direta à IQ Option não concluída.")
        candles_1m = normalize_market_candles(raw_1m.get("candles"))
        candles_5m = normalize_market_candles(raw_5m.get("candles"))
        result = _backtest_result(
            candles_1m[-count:], candles_5m[-count:],
            asset, asset_id, payout, stake, "IQ Option MCP",
        )
        result["source_type"] = "live_query"
        return result
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail={"message": "Falha no backtest da IQ Option.", "error": type(exc).__name__},
        ) from exc


@app.get("/api/backtest/history")
def backtest_history(
    asset_id: int = Query(gt=0),
    limit: int = Query(default=100000, ge=100, le=100000),
    payout: float = Query(default=0.87, gt=0, le=1),
    stake: float = Query(default=10.0, gt=0),
):
    """Backtest usando todo o histórico solicitado no banco persistente."""
    asset = _validate_backtest_asset(asset_id)
    try:
        candles_1m = get_history(asset_id, "1m", limit)
        candles_5m = get_history(asset_id, "5m", limit)
        if len(candles_1m) < 100 or len(candles_5m) < 100:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "Histórico insuficiente para backtest.",
                    "available": {"1m": len(candles_1m), "5m": len(candles_5m)},
                    "minimum_per_timeframe": 100,
                },
            )
        return _backtest_result(
            candles_1m, candles_5m, asset, asset_id,
            payout, stake, "Railway SQLite historical database",
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail={"message": "Falha no backtest do banco histórico.", "error": type(exc).__name__},
        ) from exc


@app.get("/api/backtest/compare")
async def backtest_compare(
    asset_id: int = Query(gt=0),
    count: int = Query(default=1000, ge=100, le=1000),
    payout: float = Query(default=0.87, gt=0, le=1),
    stake: float = Query(default=10.0, gt=0),
):
    """
    Compara IQ Option e banco histórico no intervalo temporal comum.
    Também apresenta os backtests completos de cada fonte separadamente.
    """
    asset = _validate_backtest_asset(asset_id)
    try:
        raw_1m = await get_iqoption_candles(asset_id, "1m", count)
        raw_5m = await get_iqoption_candles(asset_id, "5m", count)
        if not raw_1m.get("success") or not raw_5m.get("success"):
            raise RuntimeError("Consulta direta à IQ Option não concluída.")

        iq_1m = normalize_market_candles(raw_1m.get("candles"))[-count:]
        iq_5m = normalize_market_candles(raw_5m.get("candles"))[-count:]
        db_1m = get_history(asset_id, "1m", 100000)
        db_5m = get_history(asset_id, "5m", 100000)

        if len(db_1m) < 100 or len(db_5m) < 100:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "Histórico local insuficiente para comparação.",
                    "available": {"1m": len(db_1m), "5m": len(db_5m)},
                    "minimum_per_timeframe": 100,
                },
            )

        iq_start = max(_epoch(iq_1m[0]), _epoch(iq_5m[0]))
        iq_end = min(_epoch(iq_1m[-1]), _epoch(iq_5m[-1]))
        db_start = max(_epoch(db_1m[0]), _epoch(db_5m[0]))
        db_end = min(_epoch(db_1m[-1]), _epoch(db_5m[-1]))
        common_start = max(iq_start, db_start)
        common_end = min(iq_end, db_end)

        if common_end <= common_start:
            raise HTTPException(
                status_code=409,
                detail="As fontes não possuem intervalo temporal comum.",
            )

        iq_common_1m = _filter_range(iq_1m, common_start, common_end)
        iq_common_5m = _filter_range(iq_5m, common_start, common_end)
        db_common_1m = _filter_range(db_1m, common_start, common_end)
        db_common_5m = _filter_range(db_5m, common_start, common_end)

        minimum = 100
        if min(len(iq_common_1m), len(iq_common_5m),
               len(db_common_1m), len(db_common_5m)) < minimum:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "Intervalo comum possui menos de 100 candles em pelo menos uma série.",
                    "common_candles": {
                        "iqoption": {"1m": len(iq_common_1m), "5m": len(iq_common_5m)},
                        "history": {"1m": len(db_common_1m), "5m": len(db_common_5m)},
                    },
                },
            )

        return {
            "asset": asset,
            "asset_id": asset_id,
            "comparison_period_utc": {
                "start": datetime.fromtimestamp(common_start, timezone.utc).isoformat(),
                "end": datetime.fromtimestamp(common_end, timezone.utc).isoformat(),
            },
            "same_period_comparison": {
                "iqoption": _backtest_result(
                    iq_common_1m, iq_common_5m, asset, asset_id,
                    payout, stake, "IQ Option MCP - common period",
                ),
                "historical_database": _backtest_result(
                    db_common_1m, db_common_5m, asset, asset_id,
                    payout, stake, "Railway SQLite - common period",
                ),
            },
            "data_quality": {
                "1m": _compare_candle_sets(iq_common_1m, db_common_1m),
                "5m": _compare_candle_sets(iq_common_5m, db_common_5m),
            },
            "full_source_backtest_counts": {
                "iqoption": {"1m": len(iq_1m), "5m": len(iq_5m)},
                "historical_database": {"1m": len(db_1m), "5m": len(db_5m)},
            },
            "note": (
                "A comparação de desempenho usa somente o intervalo temporal comum. "
                "Diferenças de candles são reportadas separadamente. "
                "Resultados históricos não garantem desempenho futuro."
            ),
            "execution_enabled": False,
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail={"message": "Falha ao comparar as fontes.", "error": type(exc).__name__},
        ) from exc



@app.post("/api/analyze")
def analyze(request: AnalyzeRequest):
    """Analisa candles enviados manualmente."""
    return run_analysis(request)


@app.post("/api/signal")
def signal(request: AnalyzeRequest):
    """Gera sinal para candles enviados manualmente."""

    result = run_analysis(request)

    result["warning"] = (
        "Sinal técnico experimental. "
        "Confirme em conta demo; não é garantia de resultado."
    )

    return result