from math import isfinite
from statistics import mean


def _validate(values, minimum, label):
    if len(values) < minimum:
        raise ValueError(f"São necessários pelo menos {minimum} valores para {label}.")
    if any(not isfinite(float(x)) or float(x) <= 0 for x in values):
        raise ValueError(f"Os preços de {label} devem ser positivos e finitos.")


def ema(values: list[float], period: int) -> float:
    _validate(values, period, "EMA")
    alpha = 2 / (period + 1)
    result = mean(values[:period])
    for price in values[period:]:
        result = alpha * float(price) + (1 - alpha) * result
    return result


def rsi(values: list[float], period: int = 14) -> float:
    """RSI com suavização de Wilder."""
    _validate(values, period + 1, "RSI")
    changes = [float(values[i]) - float(values[i - 1]) for i in range(1, len(values))]
    gains = [max(x, 0.0) for x in changes]
    losses = [max(-x, 0.0) for x in changes]
    avg_gain, avg_loss = mean(gains[:period]), mean(losses[:period])
    for gain, loss in zip(gains[period:], losses[period:]):
        avg_gain = ((period - 1) * avg_gain + gain) / period
        avg_loss = ((period - 1) * avg_loss + loss) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    if avg_gain == 0:
        return 0.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def macd(values: list[float]) -> dict:
    _validate(values, 35, "MACD")
    af, ass = 2 / 13, 2 / 27
    fast, slow = mean(values[:12]), mean(values[:26])
    line_values = []
    for i, price in enumerate(values):
        if i >= 12:
            fast = af * float(price) + (1 - af) * fast
        if i >= 26:
            slow = ass * float(price) + (1 - ass) * slow
        if i >= 25:
            line_values.append(fast - slow)
    signal = mean(line_values[:9])
    alpha = 2 / 10
    for value in line_values[9:]:
        signal = alpha * value + (1 - alpha) * signal
    line = line_values[-1]
    return {"line": line, "signal": signal, "histogram": line - signal}


def analyze_candles(candles: list[dict]) -> dict:
    if len(candles) < 50:
        raise ValueError("Envie pelo menos 50 candles para a estratégia de confirmação.")
    normalized = []
    for i, item in enumerate(candles):
        try:
            o, h, low, c = (float(item[k]) for k in ("open", "high", "low", "close"))
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Candle inválido na posição {i}: OHLC ausente ou inválido.") from exc
        if not all(isfinite(x) and x > 0 for x in (o, h, low, c)):
            raise ValueError(f"Candle {i}: preços devem ser positivos e finitos.")
        if h < max(o, c, low) or low > min(o, c, h):
            raise ValueError(f"Candle {i}: máxima/mínima incompatível com OHLC.")
        normalized.append({"open": o, "high": h, "low": low, "close": c})

    closes = [x["close"] for x in normalized]
    fast, slow = ema(closes, 9), ema(closes, 21)
    momentum, macd_data = rsi(closes, 14), macd(closes)
    last = normalized[-1]

    up_trend = fast > slow and last["close"] > fast
    down_trend = fast < slow and last["close"] < fast
    up_macd = macd_data["histogram"] > 0 and macd_data["line"] > macd_data["signal"]
    down_macd = macd_data["histogram"] < 0 and macd_data["line"] < macd_data["signal"]

    checks = {
        "trend": {"call": up_trend, "put": down_trend},
        "rsi": {"call": 50 <= momentum <= 68, "put": 32 <= momentum <= 50},
        "macd": {"call": up_macd, "put": down_macd},
        "last_candle": {"call": last["close"] > last["open"], "put": last["close"] < last["open"]},
    }
    call_count = sum(v["call"] for v in checks.values())
    put_count = sum(v["put"] for v in checks.values())

    if up_trend and up_macd and call_count >= 3:
        decision, trend, confirmations = "CALL", "alta", call_count
        reason = "Tendência de alta, MACD positivo e pelo menos 3 de 4 confirmações alinhadas."
    elif down_trend and down_macd and put_count >= 3:
        decision, trend, confirmations = "PUT", "baixa", put_count
        reason = "Tendência de baixa, MACD negativo e pelo menos 3 de 4 confirmações alinhadas."
    else:
        decision, trend = "WAIT", "indefinida ou sem confirmação suficiente"
        confirmations = max(call_count, put_count)
        reason = "Confirmações insuficientes ou indicadores divergentes; aguardar."

    return {
        "signal": decision,
        "strategy": "confirmation",
        "indicators": {
            "ema_9": round(fast, 6), "ema_21": round(slow, 6),
            "rsi_14": round(momentum, 2),
            "macd_line": round(macd_data["line"], 8),
            "macd_signal": round(macd_data["signal"], 8),
            "macd_histogram": round(macd_data["histogram"], 8),
        },
        "confirmations": {"call": call_count, "put": put_count, "required": 3, "checks": checks},
        "trend": trend, "reason": reason, "data_points": len(closes),
        "execution_enabled": False,
        "disclaimer": "Sinal experimental. Não é recomendação nem garantia de lucro. Valide em conta demo.",
    }
