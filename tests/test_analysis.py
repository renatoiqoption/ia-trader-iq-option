from app.analysis import analyze_candles, ema, rsi


def candles_from_closes(closes):
    result, previous = [], closes[0]
    for i, close in enumerate(closes):
        result.append({
            "timestamp": str(i), "open": previous,
            "high": max(previous, close) + 0.0002,
            "low": min(previous, close) - 0.0002, "close": close,
        })
        previous = close
    return result


def test_ema_positive():
    assert ema([1 + i * 0.01 for i in range(30)], 9) > 0


def test_rsi_strong_uptrend():
    assert rsi([1 + i * 0.001 for i in range(40)]) > 90


def test_execution_is_disabled():
    result = analyze_candles(candles_from_closes([1.1 + i * 0.0001 for i in range(60)]))
    assert result["execution_enabled"] is False
    assert result["signal"] in {"CALL", "PUT", "WAIT"}


def test_minimum_50_candles():
    try:
        analyze_candles(candles_from_closes([1.1 + i * 0.0001 for i in range(30)]))
    except ValueError as exc:
        assert "50 candles" in str(exc)
    else:
        raise AssertionError("Esperado erro para menos de 50 candles.")
