from datetime import datetime, timezone

from app.backtest import _temporal_stability


def ts(value):
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp()


def trade(date, outcome, profit):
    return {
        "entry_timestamp": ts(date),
        "outcome": outcome,
        "profit": profit,
    }


def test_temporal_stability_groups_weeks_and_weekdays():
    trades = [
        trade("2026-12-07T10:00:00", "WIN", 8.7),
        trade("2026-12-07T11:00:00", "LOSS", -10.0),
        trade("2026-12-14T10:00:00", "WIN", 8.7),
    ]
    result = _temporal_stability(trades, payout=0.87, stake=10.0)
    assert result["weeks_observed"] == 2
    assert result["profitable_weeks"] == 1
    assert result["streaks"]["max_consecutive_wins"] == 1
    assert result["streaks"]["max_consecutive_losses"] == 1
    assert result["weekly"][0]["sample_status"] == "amostra_pequena"
    assert any(row["period"] == "Segunda" for row in result["weekdays"])


def test_temporal_stability_empty_sample_is_safe():
    result = _temporal_stability([], payout=0.87, stake=10.0)
    assert result["weeks_observed"] == 0
    assert result["profitable_weeks_percent"] == 0.0
    assert result["weekly"] == []
