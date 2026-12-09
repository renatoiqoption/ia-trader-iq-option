import os
from typing import Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.mcp_client import inspect_iqoption_mcp

from app.analysis import analyze_candles

app = FastAPI(
    title="IA Trader IQ Option",
    version="0.2.0",
    description="API experimental de análise técnica e geração de sinais. Não executa operações.",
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
            raise ValueError("A máxima deve ser o maior valor do candle.")
        if self.low > min(self.open, self.close, self.high):
            raise ValueError("A mínima deve ser o menor valor do candle.")
        return self


class AnalyzeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset: Literal["EUR/USD", "GBP/USD", "USD/JPY"]
    timeframe: Literal["1m", "5m"]
    candles: list[Candle] = Field(min_length=50, max_length=500)


def run_analysis(request: AnalyzeRequest) -> dict:
    try:
        result = analyze_candles([c.model_dump() for c in request.candles])
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    result.update({"asset": request.asset, "timeframe": request.timeframe})
    return result


@app.get("/")
def root():
    return {"name": "IA Trader IQ Option", "version": "0.2.0", "status": "online", "mode": "signals_only"}


@app.get("/health")
def health():
    return {"status": "ok", "execution_enabled": False}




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
        "iqoption_mcp_connected": mcp_status.get("connected", False),
        "mcp_tools_count": mcp_status.get("tools_count", 0),
        "mcp_tools": mcp_status.get("tools", []),
        "capabilities": mcp_status.get("capabilities", []),
        "capabilities_error": mcp_status.get("capabilities_error"),
        "mcp_error": mcp_status.get("error"),
        "live_market_data": False,
        "order_execution": False,
        "supported_assets": ["EUR/USD", "GBP/USD", "USD/JPY"],
        "supported_timeframes": ["1m", "5m"],
        "strategy": "confirmation",
    }




@app.post("/api/analyze")
def analyze(request: AnalyzeRequest):
    return run_analysis(request)


@app.post("/api/signal")
def signal(request: AnalyzeRequest):
    result = run_analysis(request)
    result["warning"] = "Sinal técnico experimental. Confirme em conta demo; não é garantia de resultado."
    return result
