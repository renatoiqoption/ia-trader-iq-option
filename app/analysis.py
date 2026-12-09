
from math import isfinite
from statistics import mean


def _validate(values, minimum, label):
    if len(values) < minimum:
        raise ValueError(
            f"São necessários pelo menos {minimum} valores para {label}."
        )

    if any(
        not isfinite(float(x)) or float(x) <= 0
        for x in values
    ):
        raise ValueError(
            f"Os preços de {label} devem ser positivos e finitos."
        )


def ema(values: list[float], period: int) -> float:
    """Calcula a média móvel exponencial."""
    if period <= 0:
        raise ValueError("O período da EMA deve ser positivo.")

    _validate(values, period, "EMA")

    alpha = 2 / (period + 1)
    result = mean(float(x) for x in values[:period])

    for price in values[period:]:
        result = (
            alpha * float(price)
            + (1 - alpha) * result
        )

    return result


def rsi(values: list[float], period: int = 14) -> float:
    """Calcula o RSI com suavização de Wilder."""
    if period <= 0:
        raise ValueError("O período do RSI deve ser positivo.")

    _validate(values, period + 1, "RSI")

    changes = [
        float(values[i]) - float(values[i - 1])
        for i in range(1, len(values))
    ]

    gains = [max(x, 0.0) for x in changes]
    losses = [max(-x, 0.0) for x in changes]

    avg_gain = mean(gains[:period])
    avg_loss = mean(losses[:period])

    for gain, loss in zip(
        gains[period:],
        losses[period:]
    ):
        avg_gain = (
            (period - 1) * avg_gain + gain
        ) / period

        avg_loss = (
            (period - 1) * avg_loss + loss
        ) / period

    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0

    if avg_gain == 0:
        return 0.0

    rs = avg_gain / avg_loss

    return 100.0 - (100.0 / (1.0 + rs))


def macd(values: list[float]) -> dict:
    """Calcula MACD 12, 26 e sinal 9."""
    _validate(values, 35, "MACD")

    alpha_fast = 2 / 13
    alpha_slow = 2 / 27
    alpha_signal = 2 / 10

    fast = mean(float(x) for x in values[:12])
    slow = mean(float(x) for x in values[:26])

    line_values = []

    for i, price in enumerate(values):
        price = float(price)

        if i >= 12:
            fast = (
                alpha_fast * price
                + (1 - alpha_fast) * fast
            )

        if i >= 26:
            slow = (
                alpha_slow * price
                + (1 - alpha_slow) * slow
            )

        if i >= 25:
            line_values.append(fast - slow)

    signal = mean(line_values[:9])

    for value in line_values[9:]:
        signal = (
            alpha_signal * value
            + (1 - alpha_signal) * signal
        )

    line = line_values[-1]

    return {
        "line": line,
        "signal": signal,
        "histogram": line - signal,
    }


def analyze_candles(candles: list[dict]) -> dict:
    """
    Analisa candles OHLC e retorna CALL, PUT ou WAIT.
    Não executa operações.
    """

    if len(candles) < 50:
        raise ValueError(
            "Envie pelo menos 50 candles para a estratégia de confirmação."
        )

    normalized = []

    for i, item in enumerate(candles):
        try:
            open_price = float(item["open"])
            high = float(item["high"])
            low = float(item["low"])
            close = float(item["close"])

        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(
                f"Candle inválido na posição {i}: "
                "OHLC ausente ou inválido."
            ) from exc

        prices = (
            open_price,
            high,
            low,
            close,
        )

        if not all(
            isfinite(x) and x > 0
            for x in prices
        ):
            raise ValueError(
                f"Candle {i}: preços devem ser positivos e finitos."
            )

        if high < max(open_price, close, low):
            raise ValueError(
                f"Candle {i}: máxima incompatível com OHLC."
            )

        if low > min(open_price, close, high):
            raise ValueError(
                f"Candle {i}: mínima incompatível com OHLC."
            )

        normalized.append({
            "open": open_price,
            "high": high,
            "low": low,
            "close": close,
        })

    closes = [
        candle["close"]
        for candle in normalized
    ]

    # Indicadores técnicos
    ema_fast = ema(closes, 9)
    ema_slow = ema(closes, 21)
    momentum = rsi(closes, 14)
    macd_data = macd(closes)

    last = normalized[-1]

    # Confirmação da tendência
    up_trend = (
        ema_fast > ema_slow
        and last["close"] > ema_fast
    )

    down_trend = (
        ema_fast < ema_slow
        and last["close"] < ema_fast
    )

    # Confirmação do MACD
    up_macd = (
        macd_data["histogram"] > 0
        and macd_data["line"] > macd_data["signal"]
    )

    down_macd = (
        macd_data["histogram"] < 0
        and macd_data["line"] < macd_data["signal"]
    )

    # Critérios de confirmação
    checks = {
        "trend": {
            "call": up_trend,
            "put": down_trend,
        },

        "rsi": {
            "call": 50 < momentum <= 68,
            "put": 32 <= momentum < 50,
        },

        "macd": {
            "call": up_macd,
            "put": down_macd,
        },

        "last_candle": {
            "call": last["close"] > last["open"],
            "put": last["close"] < last["open"],
        },
    }

    call_count = sum(
        check["call"]
        for check in checks.values()
    )

    put_count = sum(
        check["put"]
        for check in checks.values()
    )

    # Decisão final
    if (
        up_trend
        and up_macd
        and call_count >= 3
    ):
        decision = "CALL"
        trend = "alta"
        confirmations = call_count

        reason = (
            "Tendência de alta, MACD positivo "
            "e pelo menos 3 de 4 confirmações alinhadas."
        )

    elif (
        down_trend
        and down_macd
        and put_count >= 3
    ):
        decision = "PUT"
        trend = "baixa"
        confirmations = put_count

        reason = (
            "Tendência de baixa, MACD negativo "
            "e pelo menos 3 de 4 confirmações alinhadas."
        )

    else:
        decision = "WAIT"
        trend = "indefinida ou sem confirmação suficiente"
        confirmations = max(
            call_count,
            put_count
        )

        reason = (
            "Confirmações insuficientes ou indicadores "
            "divergentes; aguardar."
        )

    return {
        "signal": decision,
        "strategy": "confirmation",

        "indicators": {
            "ema_9": round(ema_fast, 6),
            "ema_21": round(ema_slow, 6),
            "rsi_14": round(momentum, 2),
            "macd_line": round(macd_data["line"], 8),
            "macd_signal": round(macd_data["signal"], 8),
            "macd_histogram": round(
                macd_data["histogram"],
                8
            ),
        },

        "confirmations": {
            "call": call_count,
            "put": put_count,
            "total": 4,
            "required": 3,
            "aligned": confirmations,
            "checks": checks,
        },

        "trend": trend,
        "reason": reason,
        "data_points": len(closes),

        "execution_enabled": False,

        "disclaimer": (
            "Sinal experimental. Não é recomendação "
            "nem garantia de lucro. Valide em conta demo."
        ),
    }
