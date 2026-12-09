
import os
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.analysis import analyze_candles
from app.mcp_client import (
    inspect_iqoption_mcp,
    get_iqoption_assets,
    get_iqoption_candles,
)

app = FastAPI(
    title="IA Trader IQ Option",
    version="0.3.0",
    description=(
        "API experimental de análise técnica e geração de sinais. "
        "Não executa operações."
    ),
)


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
    candles: list[Candle] = Field(min_length=50, max_length=500)


class MarketCandlesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asset_id: int = Field(gt=0)
    timeframe: Literal["1m", "5m"]
    count: int = Field(default=100, ge=50, le=1000)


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
        "version": "0.3.0",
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
    try:
        result = await get_iqoption_candles(
            asset_id=asset_id,
            timeframe=timeframe,
            count=count,
        )

        return result

    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc

    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "message": "Falha na consulta de candles da IQ Option.",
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
