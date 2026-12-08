from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from typing import Literal
from app.analysis import analyze_candles

app = FastAPI(
    title="IA Trader IQ Option",
    version="0.1.0",
    description="API de análise técnica e geração de sinais. Não executa operações."
)

class Candle(BaseModel):
    timestamp: str
    open: float
    high: float
    low: float
    close: float

class AnalyzeRequest(BaseModel):
    asset: str = Field(min_length=3, max_length=20)
    timeframe: Literal["1m", "5m", "15m"] = "1m"
    candles: list[Candle] = Field(min_length=30, max_length=500)

@app.get("/")
def root():
    return {"name": "IA Trader IQ Option", "status": "online", "mode": "signals_only"}

@app.get("/health")
def health():
    return {"status": "ok"}

@app.get("/api/status")
def status():
    return {
        "service": "online",
        "iqoption_mcp_configured": bool(__import__("os").getenv("IQOPTION_MCP_URL")
                                        and __import__("os").getenv("IQOPTION_MCP_TOKEN")),
        "live_market_data": False,
        "order_execution": False,
        "note": "A integração MCP ainda precisa ser validada antes de habilitar dados ao vivo."
    }

@app.post("/api/analyze")
def analyze(request: AnalyzeRequest):
    result = analyze_candles([c.model_dump() for c in request.candles])
    result.update({"asset": request.asset.upper(), "timeframe": request.timeframe})
    return result

@app.post("/api/signal")
def signal(request: AnalyzeRequest):
    result = analyze_candles([c.model_dump() for c in request.candles])
    if result["signal"] == "WAIT":
        return result | {"asset": request.asset.upper(), "timeframe": request.timeframe}
    return result | {
        "asset": request.asset.upper(),
        "timeframe": request.timeframe,
        "warning": "Sinal técnico experimental; confirme em conta demo. Não é garantia de resultado."
    }
