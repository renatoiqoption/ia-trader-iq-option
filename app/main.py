from pathlib import Path

code = '''import os
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)

from app.analysis import analyze_candles
from app.backtest import run_backtest
from app.mcp_client import (
    inspect_iqoption_mcp,
    get_iqoption_assets,
    get_iqoption_candles,
)


APP_VERSION = "0.8.1"

app = FastAPI(
    title="IA Trader IQ Option",
    version=APP_VERSION,
    description=(
        "API de análise técnica, confirmação em dois tempos gráficos "
        "e backtest histórico. Somente leitura. "
        "Não executa operações."
    ),
)


# IDs confirmados dos ativos OTC.
ASSET_BY_ID = {
    76: "EUR/USD",
    81: "GBP/USD",
    85: "USD/JPY",
}


TIMEFRAME_SECONDS = {
    "1m": 60,
    "5m": 300,
}

ENTRY_TIMEFRAME = "1m"
TREND_TIMEFRAME = "5m"
SUGGESTED_EXPIRY_MINUTES = 5


class Candle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timestamp: str = Field(min_length=1, max_length=64)
    open: float = Field(gt=0)
    high: float = Field(gt=0)
    low: float = Field(gt=0)
    close: float = Field(gt=0)

    @model_validator(mode="after")
    def validate_ohlc(self):
        if self.high < max(self.open, self.close, self.low):
            raise ValueError(
                "A máxima deve ser o maior valor do candle."
            )

        if self.low > min(self.open, self.close, self.high):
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
    """
    Converte os candles da IQ Option para o formato
    utilizado pelos módulos analysis.py e backtest.py.
    """

    # Trata estruturas como:
    # {"candles": {"candles": [...]}}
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

            high_value = item.get("max", item.get("high"))
            low_value = item.get("min", item.get("low"))

            if high_value is None or low_value is None:
                raise ValueError("Máxima ou mínima ausente.")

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
        key=lambda candle: candle["timestamp"]
    )

    if len(normalized) < 50:
        raise ValueError(
            "A IQ Option retornou menos de 50 candles válidos."
        )

    return normalized


def run_analysis(request: AnalyzeRequest) -> dict:
    """
    Executa a análise técnica de um único período.
    """

    try:
        result = analyze_candles(
            [c.model_dump() for c in request.candles]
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
    Classifica a tendência em 5 minutos somente quando
    a direção técnica e o sinal operacional concordam.
    """

    trend = str(
        analysis.get("trend_direction", "")
    ).strip().upper()

    signal = str(
        analysis.get("signal", "WAIT")
    ).strip().upper()

    if trend == "ALTA" and signal == "CALL":
        return "ALTA"

    if trend == "BAIXA" and signal == "PUT":
        return "BAIXA"

    return "INDEFINIDA"


async def fetch_and_analyze(
    asset_id: int,
    asset: str,
    timeframe: Literal["1m", "5m"],
    count: int,
) -> tuple[dict, list[dict]]:
    """
    Consulta candles na IQ Option e executa a análise.
    """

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
            "connected", False
        ),
        "mcp_tools_count": mcp_status.get(
            "tools_count", 0
        ),
        "mcp_tools": mcp_status.get("tools", []),
        "capabilities": mcp_status.get(
            "capabilities", []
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
    }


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
    count: int = Query(default=100, ge=50, le=1000),
):
    """
    Consulta candles históricos na IQ Option.
    """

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
    count: int = Query(default=100, ge=50, le=500),
):
    """
    Gera sinal usando:
    - 5 minutos para identificar e confirmar tendência.
    - 1 minuto para confirmar a entrada.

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
            asset_id=asset_id,
            asset=asset,
            timeframe="1m",
            count=count,
        )

        analysis_5m, candles_5m = await fetch_and_analyze(
            asset_id=asset_id,
            asset=asset,
            timeframe="5m",
            count=count,
        )

        trend_5m = classify_trend(analysis_5m)

        entry_signal_1m = str(
            analysis_1m.get("signal", "WAIT")
        ).upper()

        if trend_5m == "ALTA" and entry_signal_1m == "CALL":
            final_signal = "CALL"
            reason = (
                "Tendência e sinal confirmados em 5m "
                "e entrada confirmada em 1m."
            )

        elif trend_5m == "BAIXA" and entry_signal_1m == "PUT":
            final_signal = "PUT"
            reason = (
                "Tendência e sinal confirmados em 5m "
                "e entrada confirmada em 1m."
            )

        else:
            final_signal = "WAIT"

            if trend_5m == "INDEFINIDA":
                reason = (
                    "O gráfico de 5 minutos não apresentou "
                    "direção e sinal operacional confirmados "
                    "na mesma direção."
                )
            else:
                reason = (
                    "Os gráficos de 1m e 5m não apresentaram "
                    "confirmação na mesma direção."
                )

        return {
            "asset": asset,
            "asset_id": asset_id,
            "asset_name": f"{asset} OTC",
            "signal": final_signal,
            "suggested_expiry_minutes": SUGGESTED_EXPIRY_MINUTES,
            "strategy": "dual_timeframe_confirmation_v0.8.1",
            "trend_5m": trend_5m,
            "trend_direction_5m": analysis_5m.get(
                "trend_direction", "INDEFINIDA"
            ),
            "trend_confirmed_5m": analysis_5m.get(
                "trend_confirmed", False
            ),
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
            "warning": (
                "Sinal experimental. Não é garantia de lucro. "
                "A expiração sugerida não foi validada por backtest. "
                "Teste em conta demo antes de qualquer decisão."
            ),
        }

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
    count: int = Query(default=1000, ge=100, le=1000),
    payout: float = Query(default=0.87, gt=0, le=1),
    stake: float = Query(default=10.0, gt=0),
):
    """
    Executa backtest histórico em memória.

    Consulta candles de 1m e 5m.
    Simula entrada após o fechamento do candle de sinal.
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
    """
    Analisa candles enviados manualmente.
    """

    return run_analysis(request)


@app.post("/api/signal")
def signal(request: AnalyzeRequest):
    """
    Gera sinal para candles enviados manualmente.
    """

    result = run_analysis(request)

    result["warning"] = (
        "Sinal técnico experimental. "
        "Confirme em conta demo; não é garantia de resultado."
    )

    return result
'''

path = Path("/mnt/data/main.py")
path.write_text(code, encoding="utf-8")
compile(code, str(path), "exec")
print(f"Arquivo criado e sintaxe Python validada: {path}")
print(f"Linhas: {len(code.splitlines())}")
