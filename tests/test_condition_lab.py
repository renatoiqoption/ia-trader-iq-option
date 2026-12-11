from app.backtest import build_condition_lab


def _trade(rsi_band, confirmations, outcome="WIN", profit=8.7):
    return {
        "outcome": outcome,
        "profit": profit if outcome == "WIN" else -10.0,
        "diagnostic": {
            "rsi_band_1m": rsi_band,
            "confirmations_1m": confirmations,
        },
    }


def test_condition_lab_keeps_development_and_oos_separate():
    trades = []
    for _ in range(70):
        trades.append(_trade("40_a_50", 4))
    for _ in range(30):
        trades.append(_trade("60_a_70", 3, "LOSS", -10.0))

    result = build_condition_lab(trades, payout=0.87, stake=10.0)
    candidate = next(x for x in result["candidates"] if x["id"] == "rsi_40_60_and_confirmations_4")

    assert candidate["development"]["total_trades"] == 70
    assert candidate["out_of_sample"]["total_trades"] == 0
    assert candidate["status"] == "aguardando_amostra_oos"


def test_condition_lab_requires_minimum_sample_sizes():
    trades = [_trade("40_a_50", 4) for _ in range(10)]
    result = build_condition_lab(trades, payout=0.87, stake=10.0)
    assert all(x["status"] == "amostra_desenvolvimento_insuficiente" for x in result["candidates"])
