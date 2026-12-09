
import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.analysis import analyze_candles
from app.backtest import run_backtest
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


APP_VERSION = "0.10.0"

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