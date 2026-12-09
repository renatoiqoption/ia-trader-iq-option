from pathlib import Path

code = '''from math import isfinite
from statistics import mean


# Configurações dos filtros
ATR_PERIOD = 14
CONSOLIDATION_WINDOW = 20

# Volatilidade mínima relativa ao preço.
# 0.00002 equivale a 0,002%.
MIN_ATR_PERCENT = 0.00002

# Critérios para identificar consolidação.
MAX_EMA_GAP_ATR = 0.15
MAX_RANGE_ATR = 2.5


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

    result = mean(
        float(x) for x in values[:period]
    )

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

    fast = mean(
        float(x) for x in values[:12]
    )

    slow = mean(
        float(x) for x in values[:26]
    )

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


def atr(candles: list[dict], period: int = ATR_PERIOD) -> float:
    """Calcula o ATR usando suavização de Wilder."""

    if period <= 0:
        raise ValueError("O período do ATR deve ser positivo.")

    if len(candles) < period + 1:
        raise ValueError(
            f"São necessários pelo menos {period + 1} candles para o ATR."
        )

    true_ranges = []

    for i in range(1, len(candles)):
        current = candles[i]
        previous = candles[i - 1]

        high = current["high"]
        low = current["low"]
        previous_close = previous["close"]

        true_range = max(
            high - low,
            abs(high - previous_close),
            abs(low - previous_close),
        )

        true_ranges.append(true_range)

    result = mean(true_ranges[:period])

    for value in true_ranges[period:]:
        result = (
            (period - 1) * result + value
        ) / period

    return result


def detect_consolidation(
    candles: list[dict],
    atr_value: float,
    ema_fast: float,
    ema_slow: float,
) -> dict:
    """Identifica possível mercado lateral."""

    if atr_value <= 0:
        return {
            "is_consolidating": True,
            "range_atr": None,
            "ema_gap_atr": None,
            "reason": "ATR inválido ou igual a zero.",
        }

    recent = candles[-CONSOLIDATION_WINDOW:]

    recent_high = max(
        candle["high"] for candle in recent
    )

    recent_low = min(
        candle["low"] for candle in recent
    )

    recent_range = recent_high - recent_low

    range_atr = recent_range / atr_value

    ema_gap_atr = (
        abs(ema_fast - ema_slow) / atr_value
    )

    is_consolidating = (
        range_atr <= MAX_RANGE_ATR
        and ema_gap_atr <= MAX_EMA_GAP_ATR
    )

    if is_consolidating:
        reason = (
            "Mercado lateral: amplitude recente e "
            "distância entre as EMAs reduzidas."
        )
    else:
        reason = (
            "Não foram identificadas as duas condições "
            "de consolidação."
        )

    return {
        "is_consolidating": is_consolidating,
        "range_atr": round(range_atr, 4),
        "ema_gap_atr": round(ema_gap_atr, 4),
        "reason": reason,
    }


def analyze_candles(candles: list[dict]) -> dict:
    """
    Analisa candles OHLC e retorna CALL, PUT ou WAIT.

    Estratégia:
    - EMA 9 e EMA 21
    - RSI 14
    - MACD 12, 26 e 9
    - Candle de confirmação
    - ATR 14
    - Filtro de consolidação

    Não executa operações.
    """

    if len(candles) < 50:
        raise ValueError(
            "Envie pelo menos 50 candles para a estratégia."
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
    atr_value = atr(normalized, ATR_PERIOD)

    last = normalized[-1]

    # Filtro de volatilidade
    atr_percent = atr_value / last["close"]

    volatility_ok = (
        atr_percent >= MIN_ATR_PERCENT
    )

    # Filtro de consolidação
    consolidation = detect_consolidation(
        normalized,
        atr_value,
        ema_fast,
        ema_slow,
    )

    market_is_consolidating = (
        consolidation["is_consolidating"]
    )

    market_conditions_ok = (
        volatility_ok
        and not market_is_consolidating
    )

    # Confirmação da tendência
    up_trend = (
        ema_fast > ema_slow
        and last["close"] > ema_fast
    )

    down_trend = (
        ema_fast < ema_slow
        and last["close"] < ema_fast
    )

    # Direção técnica independente do sinal operacional
    if up_trend:
        trend_direction = "ALTA"
    elif down_trend:
        trend_direction = "BAIXA"
    else:
        trend_direction = "INDEFINIDA"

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
    if not volatility_ok:
        decision = "WAIT"
        trend = "volatilidade insuficiente"
        confirmations = max(call_count, put_count)

        reason = (
            "Operação bloqueada: volatilidade abaixo "
            "do limite mínimo definido pelo ATR."
        )

    elif market_is_consolidating:
        decision = "WAIT"
        trend = "mercado em consolidação"
        confirmations = max(call_count, put_count)

        reason = (
            "Operação bloqueada: mercado lateral "
            "identificado pelo filtro de consolidação."
        )

    elif (
        up_trend
        and up_macd
        and call_count >= 3
    ):
        decision = "CALL"
        trend = "alta"
        confirmations = call_count

        reason = (
            "Tendência de alta, MACD positivo e pelo "
            "menos 3 de 4 confirmações alinhadas. "
            "Filtros de mercado aprovados."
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
            "Tendência de baixa, MACD negativo e pelo "
            "menos 3 de 4 confirmações alinhadas. "
            "Filtros de mercado aprovados."
        )

    else:
        decision = "WAIT"
        trend = "sem confirmação suficiente"
        confirmations = max(call_count, put_count)

        reason = (
            "Confirmações insuficientes ou indicadores "
            "divergentes; aguardar."
        )

    return {
        "signal": decision,
        "strategy": "confirmation_v0.8.1",

        "indicators": {
            "ema_9": round(ema_fast, 6),
            "ema_21": round(ema_slow, 6),
            "rsi_14": round(momentum, 2),
            "macd_line": round(macd_data["line"], 8),
            "macd_signal": round(macd_data["signal"], 8),
            "macd_histogram": round(
                macd_data["histogram"],
                8,
            ),
            "atr_14": round(atr_value, 8),
            "atr_percent": round(
                atr_percent * 100,
                6,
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

        "filters": {
            "volatility": {
                "passed": volatility_ok,
                "atr_percent": round(
                    atr_percent * 100,
                    6,
                ),
                "minimum_atr_percent": (
                    MIN_ATR_PERCENT * 100
                ),
            },

            "consolidation": {
                "passed": not market_is_consolidating,
                **consolidation,
            },

            "market_conditions_ok": market_conditions_ok,
        },

        "trend": trend,
        "trend_direction": trend_direction,
        "trend_confirmed": (
            up_trend or down_trend
        ),
        "reason": reason,
        "data_points": len(closes),

        "execution_enabled": False,

        "disclaimer": (
            "Sinal experimental. Não é recomendação "
            "nem garantia de lucro. Os filtros precisam "
            "ser validados por backtest e conta demo."
        ),
    }
'''

path = Path("/mnt/data/analysis.py")
path.write_text(code, encoding="utf-8")

# Verificação de sintaxe antes de entregar
compile(code, str(path), "exec")

print(f"Arquivo criado e validado: {path}")
print(f"Linhas: {len(code.splitlines())}")
