from statistics import mean

def ema(values: list[float], period: int) -> float:
    if len(values) < period:
        raise ValueError(f"São necessários pelo menos {period} candles.")
    alpha = 2 / (period + 1)
    value = mean(values[:period])
    for price in values[period:]:
        value = alpha * price + (1 - alpha) * value
    return value

def rsi(values: list[float], period: int = 14) -> float:
    if len(values) <= period:
        raise ValueError(f"São necessários mais de {period} candles.")
    changes = [values[i] - values[i-1] for i in range(1, len(values))]
    gains = [max(change, 0) for change in changes[-period:]]
    losses = [max(-change, 0) for change in changes[-period:]]
    avg_gain, avg_loss = mean(gains), mean(losses)
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))

def analyze_candles(candles: list[dict]) -> dict:
    if len(candles) < 30:
        raise ValueError("Envie pelo menos 30 candles.")
    closes = [float(c["close"]) for c in candles]
    if any(price <= 0 for price in closes):
        raise ValueError("Os preços de fechamento devem ser positivos.")

    fast = ema(closes, 9)
    slow = ema(closes, 21)
    momentum = rsi(closes, 14)

    # Regra inicial deliberadamente conservadora; precisa de backtest e validação.
    if fast > slow and 50 <= momentum <= 68:
        decision = "CALL"
        reason = "EMA 9 acima da EMA 21 e RSI em faixa de momentum positivo."
    elif fast < slow and 32 <= momentum <= 50:
        decision = "PUT"
        reason = "EMA 9 abaixo da EMA 21 e RSI em faixa de momentum negativo."
    else:
        decision = "WAIT"
        reason = "Condições não alinhadas; aguardar."

    return {
        "signal": decision,
        "indicators": {
            "ema_9": round(fast, 6),
            "ema_21": round(slow, 6),
            "rsi_14": round(momentum, 2)
        },
        "reason": reason,
        "data_points": len(closes),
        "execution_enabled": False,
        "disclaimer": "Indicadores experimentais. Não constituem garantia de lucro."
    }
