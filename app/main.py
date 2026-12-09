
import os
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)

from app.analysis import analyze_candles
from app.mcp_client import (
    inspect_iqoption_mcp,
    get_iqoption_assets,
    get_iqoption_candles,
)


app = FastAPI(
    title="IA Trader IQ Option",
    version="0.4.0",
    description=(
        "API de análise técnica e geração de sinais. "
        "Somente leitura. Não executa operações."
    ),
)


# IDs identificados na consulta de ativos da IQ Option.
# Os três ativos são versões OTC.
ASSET_BY_ID = {
    76: "EUR/USD",
    81: "GBP/USD",
    86: "USD/JPY",
}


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
    utilizado pelo módulo analysis.py.
    """

    if isinstance(data, dict):
        if "candles" in data:
            data = data["candles"]

    if isinstance(data, dict):
        if "candles" in data:
            data = data["candles"]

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
            candle = {
                "timestamp": str(
                    item.get("from", item.get("timestamp"))
                ),
                "open": float(item["open"]),
                "high": float(
                    item.get("max", item.get("high"))
                ),
                "low": float(
                    item.get("min", item.get("low"))
                ),
                "close": float(item["close"]),
            }

            validated = Candle.model_validate(candle)
            normalized.append(validated.model_dump())

        except Exception as exc:
            raise ValueError(
                f"Não foi possível validar o candle {index}."
            ) from exc

    normalized.sort(key=lambda candle: candle["timestamp"])

    if len(normalized) < 50:
        raise ValueError(
            "A IQ Option retornou menos de 50 candles válidos."
        )

    return normalized


def run_analysis(request: AnalyzeRequest) -> dict:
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


@app.get("/")
def root():
    return {
        "name": "IA Trader IQ Option",
        "version": "0.4.0",
        "status": "online",
        "mode": "signals_only",
        "execution_enabled": False,
    }


@app.get("/health")
def health():
    return {
        "status": "ok",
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
        "order_execution": False,
        "supported_assets": [
            "EUR/USD",
            "GBP/USD",
            "USD/JPY",
        ],
        "supported_timeframes": ["1m", "5m"],
        "strategy": "confirmation",
    }


@app.get("/api/assets")
async def assets():
    result = await get_iqoption_assets()

    if not result.get("success"):
        raise HTTPException(
            status_code=502,
            detail={
                "message": (
                    "Não foi possível consultar os ativos."
                ),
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
    timeframe: Literal["1m", "5m"] = "1m",
    count: int = Query(default=100, ge=50, le=500),
):
    """
    Busca candles na IQ Option e gera um sinal técnico.
    Não executa operações.
    """

    asset = ASSET_BY_ID.get(asset_id)

    if asset is None:
        raise HTTPException(
            status_code=400,
            detail=(
                "Ativo não reconhecido. Consulte /api/assets "
                "e utilize um dos IDs configurados."
            ),
        )

    try:
        market_data = await get_iqoption_candles(
            asset_id=asset_id,
            timeframe=timeframe,
            count=count,
        )

        if not market_data.get("success"):
            raise HTTPException(
                status_code=502,
                detail="Falha ao buscar candles na IQ Option.",
            )

        normalized = normalize_market_candles(
            market_data.get("candles")
        )

        request = AnalyzeRequest(
            asset=asset,
            timeframe=timeframe,
            candles=normalized[-count:],
        )

        result = run_analysis(request)

        result.update({
            "asset_id": asset_id,
            "asset_name": f"{asset} OTC",
            "candles_received": len(normalized),
            "last_candle_timestamp": (
                normalized[-1]["timestamp"]
            ),
            "data_source": "IQ Option MCP",
            "execution_enabled": False,
            "warning": (
                "Sinal experimental. Não é garantia de lucro. "
                "Valide em conta demo antes de qualquer decisão."
            ),
        })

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
                "message": (
                    "Não foi possível gerar o sinal de mercado."
                ),
                "error": type(exc).__name__,
            },
        ) from exc


@app.post("/api/analyze")
def analyze(request: AnalyzeRequest):
    return run_analysis(request)


@app.post("/api/signal")
def signal(request: AnalyzeRequest):
    result = run_analysis(request)

    result["warning"] = (
        "Sinal técnico experimental. "
        "Confirme em conta demo; não é garantia de resultado."
    )

    return result
