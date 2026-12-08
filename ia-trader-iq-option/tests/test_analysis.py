from app.analysis import analyze_candles

def test_analysis_returns_valid_signal():
    candles = []
    price = 1.10
    for i in range(40):
        price += 0.0001
        candles.append({
            "timestamp": str(i),
            "open": price - 0.00005,
            "high": price + 0.0001,
            "low": price - 0.0001,
            "close": price
        })
    result = analyze_candles(candles)
    assert result["signal"] in {"CALL", "PUT", "WAIT"}
    assert result["execution_enabled"] is False
