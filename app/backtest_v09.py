from bisect import bisect_right
from datetime import datetime, timezone
from math import isfinite
from typing import Any

from app.analysis import analyze_candles

STRATEGY_VERSION = "dual_timeframe_confirmation_v0.9.0"
EXPIRY_MINUTES = 5
EXPIRY_SECONDS = EXPIRY_MINUTES * 60
ONE_MINUTE_SECONDS = 60
FIVE_MINUTE_SECONDS = 300
ANALYSIS_WINDOW = 100
MINIMUM_ANALYSIS_CANDLES = 50
DEFAULT_MINIMUM_HISTORY = 100
MINIMUM_VALIDATION_TRADES = 30


def _timestamp(value: Any) -> float:
    """Converte timestamp ISO 8601 ou Unix para segundos."""
    if isinstance(value, (int, float)):
        result = float(value)
        if not isfinite(result):
            raise ValueError("Timestamp não finito.")
        return result
    text = str(value).strip()
    try:
        result = float(text)
        if not isfinite(result):
            raise ValueError("Timestamp não finito.")
        return result
    except ValueError:
        pass
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _validate_candles(candles: list[dict], minimum: int = DEFAULT_MINIMUM_HISTORY) -> list[dict]:
    """Valida OHLC, preços e timestamps, sem esconder lacunas."""
    if not isinstance(candles, list) or len(candles) < minimum:
        raise ValueError(f"São necessários pelo menos {minimum} candles.")
    result = []
    for index, candle in enumerate(candles):
        if not isinstance(candle, dict):
            raise ValueError(f"Candle inválido na posição {index}.")
        try:
            timestamp = _timestamp(candle["timestamp"])
            prices = {
                "open": float(candle["open"]),
                "high": float(candle["high"]),
                "low": float(candle["low"]),
                "close": float(candle["close"]),
            }
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Candle inválido na posição {index}: campos ausentes ou inválidos.") from exc
        if not isfinite(timestamp):
            raise ValueError(f"Timestamp inválido no candle {index}.")
        if not all(isfinite(v) and v > 0 for v in prices.values()):
            raise ValueError(f"Preços inválidos no candle {index}.")
        if prices["high"] < max(prices["open"], prices["close"], prices["low"]):
            raise ValueError(f"Máxima incompatível no candle {index}.")
        if prices["low"] > min(prices["open"], prices["close"], prices["high"]):
            raise ValueError(f"Mínima incompatível no candle {index}.")
        result.append({"timestamp": timestamp, **prices})
    result.sort(key=lambda item: item["timestamp"])
    for previous, current in zip(result, result[1:]):
        if current["timestamp"] <= previous["timestamp"]:
            raise ValueError("Existem timestamps duplicados ou inválidos.")
    return result


def _is_contiguous(candles: list[dict], expected_interval: int, tolerance: float = 1.0) -> bool:
    if len(candles) < 2:
        return False
    return all(
        abs((current["timestamp"] - previous["timestamp"]) - expected_interval) <= tolerance
        for previous, current in zip(candles, candles[1:])
    )


def _count_gaps(candles: list[dict], expected_interval: int) -> int:
    return sum(
        1 for previous, current in zip(candles, candles[1:])
        if current["timestamp"] - previous["timestamp"] > expected_interval + 1
    )


def _count_irregular_intervals(candles: list[dict], expected_interval: int, tolerance: float = 1.0) -> int:
    return sum(
        1 for previous, current in zip(candles, candles[1:])
        if abs((current["timestamp"] - previous["timestamp"]) - expected_interval) > tolerance
    )


def _analyze_window(candles: list[dict]) -> dict:
    analysis_input = [
        {"open": c["open"], "high": c["high"], "low": c["low"], "close": c["close"]}
        for c in candles
    ]
    return analyze_candles(analysis_input)


def _confirmed_trend(analysis: dict) -> str:
    direction = str(analysis.get("trend_direction", "")).strip().upper()
    signal = str(analysis.get("signal", "WAIT")).strip().upper()
    if direction == "ALTA" and signal == "CALL":
        return "ALTA"
    if direction == "BAIXA" and signal == "PUT":
        return "BAIXA"
    return "INDEFINIDA"


def _format_time(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def _trade_statistics(trades: list[dict], payout: float, stake: float) -> dict:
    wins = sum(t["outcome"] == "WIN" for t in trades)
    losses = sum(t["outcome"] == "LOSS" for t in trades)
    ties = sum(t["outcome"] == "TIE" for t in trades)
    decided = wins + losses
    accuracy = wins / decided * 100 if decided else 0.0
    net_profit = sum(t["profit"] for t in trades)
    gross_wins = sum(t["profit"] for t in trades if t["outcome"] == "WIN")
    gross_losses = abs(sum(t["profit"] for t in trades if t["outcome"] == "LOSS"))
    profit_factor = gross_wins / gross_losses if gross_losses > 0 else None
    equity = peak = max_drawdown = 0.0
    for trade in trades:
        equity += trade["profit"]
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, peak - equity)
    return {
        "total_trades": len(trades),
        "wins": wins,
        "losses": losses,
        "ties": ties,
        "accuracy_percent": round(accuracy, 2),
        "break_even_percent": round(100 / (1 + payout), 2),
        "net_profit": round(net_profit, 2),
        "gross_wins": round(gross_wins, 2),
        "gross_losses": round(gross_losses, 2),
        "profit_factor": round(profit_factor, 3) if profit_factor is not None else None,
        "max_drawdown": round(max_drawdown, 2),
        "gross_stake": round(len(trades) * stake, 2),
        "average_profit_per_trade": round(net_profit / len(trades), 2) if trades else 0.0,
    }


def _direction_statistics(trades: list[dict], direction: str, payout: float, stake: float) -> dict:
    return _trade_statistics([t for t in trades if t["signal"] == direction], payout, stake)


def _hourly_statistics(trades: list[dict], payout: float, stake: float) -> dict:
    grouped: dict[str, list[dict]] = {}
    for trade in trades:
        hour = datetime.fromtimestamp(trade["entry_timestamp"], timezone.utc).strftime("%H:00 UTC")
        grouped.setdefault(hour, []).append(trade)
    return {hour: _trade_statistics(items, payout, stake) for hour, items in sorted(grouped.items())}


def _segment_statistics(trades: list[dict], payout: float, stake: float) -> dict:
    return {
        "overall": _trade_statistics(trades, payout, stake),
        "call": _direction_statistics(trades, "CALL", payout, stake),
        "put": _direction_statistics(trades, "PUT", payout, stake),
        "by_hour_utc": _hourly_statistics(trades, payout, stake),
    }


def run_backtest(
    candles_1m: list[dict],
    candles_5m: list[dict],
    asset: str,
    payout: float = 0.87,
    stake: float = 10.0,
) -> dict:
    """
    Backtest v0.9.0. Mantém confirmação em 5m e entrada em 1m.
    Só usa candles fechados, descarta janelas com lacunas, não permite
    operações sobrepostas e nunca envia ordens à corretora.
    """
    if not isfinite(payout) or not 0 < payout <= 1:
        raise ValueError("Payout deve estar entre 0 e 1.")
    if not isfinite(stake) or stake <= 0:
        raise ValueError("Stake deve ser positiva e finita.")
    if not isinstance(asset, str) or not asset.strip():
        raise ValueError("Informe o nome do ativo.")

    one = _validate_candles(candles_1m)
    five = _validate_candles(candles_5m)
    five_end_times = [c["timestamp"] + FIVE_MINUTE_SECONDS for c in five]

    trades = []
    wait_count = skipped_count = overlap_blocked_count = 0
    trend_unconfirmed_count = entry_unconfirmed_count = market_filter_blocked_count = 0
    next_available_time = 0.0

    for i in range(MINIMUM_ANALYSIS_CANDLES - 1, len(one) - EXPIRY_MINUTES):
        signal_close_time = one[i]["timestamp"] + ONE_MINUTE_SECONDS
        if signal_close_time < next_available_time:
            overlap_blocked_count += 1
            continue

        # Usa apenas candles de 5m cujo fechamento já ocorreu.
        five_count = bisect_right(five_end_times, signal_close_time)
        if five_count < MINIMUM_ANALYSIS_CANDLES:
            skipped_count += 1
            continue

        window_1m = one[max(0, i - ANALYSIS_WINDOW + 1):i + 1]
        window_5m = five[max(0, five_count - ANALYSIS_WINDOW):five_count]
        if not _is_contiguous(window_1m, ONE_MINUTE_SECONDS):
            skipped_count += 1
            continue
        if not _is_contiguous(window_5m, FIVE_MINUTE_SECONDS):
            skipped_count += 1
            continue

        try:
            analysis_1m = _analyze_window(window_1m)
            analysis_5m = _analyze_window(window_5m)
        except (ValueError, TypeError, KeyError):
            skipped_count += 1
            continue

        filters_1m = analysis_1m.get("filters", {})
        filters_5m = analysis_5m.get("filters", {})
        if not filters_1m.get("market_conditions_ok", False) or not filters_5m.get("market_conditions_ok", False):
            market_filter_blocked_count += 1
            wait_count += 1
            continue

        trend_5m = _confirmed_trend(analysis_5m)
        if trend_5m == "INDEFINIDA":
            trend_unconfirmed_count += 1
            wait_count += 1
            continue

        entry_signal_1m = str(analysis_1m.get("signal", "WAIT")).strip().upper()
        if entry_signal_1m not in ("CALL", "PUT"):
            entry_unconfirmed_count += 1
            wait_count += 1
            continue
        if trend_5m == "ALTA" and entry_signal_1m == "CALL":
            final_signal = "CALL"
        elif trend_5m == "BAIXA" and entry_signal_1m == "PUT":
            final_signal = "PUT"
        else:
            entry_unconfirmed_count += 1
            wait_count += 1
            continue

        entry_index = i + 1
        expiry_index = i + EXPIRY_MINUTES
        if expiry_index >= len(one):
            skipped_count += 1
            continue
        entry_candle = one[entry_index]
        expiry_candle = one[expiry_index]
        entry_time = entry_candle["timestamp"]
        expected_expiry = entry_time + EXPIRY_SECONDS
        actual_expiry = expiry_candle["timestamp"] + ONE_MINUTE_SECONDS
        if abs(actual_expiry - expected_expiry) > 1:
            skipped_count += 1
            continue

        expected_times = [entry_time + j * ONE_MINUTE_SECONDS for j in range(EXPIRY_MINUTES)]
        actual_times = [one[j]["timestamp"] for j in range(entry_index, entry_index + EXPIRY_MINUTES)]
        if actual_times != expected_times:
            skipped_count += 1
            continue

        entry_price = entry_candle["open"]
        exit_price = expiry_candle["close"]
        tolerance = max(abs(entry_price) * 1e-8, 1e-10)
        if abs(exit_price - entry_price) <= tolerance:
            outcome, profit = "TIE", 0.0
        elif (final_signal == "CALL" and exit_price > entry_price) or (final_signal == "PUT" and exit_price < entry_price):
            outcome, profit = "WIN", stake * payout
        else:
            outcome, profit = "LOSS", -stake

        trades.append({
            "signal": final_signal,
            "outcome": outcome,
            "entry_time": _format_time(entry_time),
            "expiry_time": _format_time(expected_expiry),
            "entry_timestamp": entry_time,
            "entry_price": entry_price,
            "exit_price": exit_price,
            "profit": round(profit, 2),
            "trend_5m": trend_5m,
            "entry_signal_1m": entry_signal_1m,
        })
        next_available_time = expected_expiry

    # Divide cronologicamente os trades concluídos; não embaralha a amostra.
    split_index = int(len(trades) * 0.70)
    if trades and split_index == 0:
        split_index = 1
    development_trades = trades[:split_index]
    validation_trades = trades[split_index:]

    validation_count = len(validation_trades)
    if validation_count == 0:
        validation_quality = "sem_amostra"
    elif validation_count < MINIMUM_VALIDATION_TRADES:
        validation_quality = "amostra_pequena"
    else:
        validation_quality = "amostra_minima_atingida"

    public_trades = [
        {key: value for key, value in trade.items() if key != "entry_timestamp"}
        for trade in trades
    ]

    return {
        "asset": asset,
        "strategy": STRATEGY_VERSION,
        "periods": {"entry": "1m", "trend": "5m", "expiry_minutes": EXPIRY_MINUTES},
        "simulation": {
            "payout": payout,
            "stake": stake,
            "execution_enabled": False,
            "entry_rule": "Abertura do candle seguinte ao sinal de 1m.",
            "expiry_rule": "Fechamento do quinto candle de 1m após a entrada.",
            "overlapping_trades": False,
            "tie_rule": "Empate considerado como retorno zero.",
            "market_filters_required_on_both_timeframes": True,
            "trend_confirmation_required_on_5m": True,
            "entry_confirmation_required_on_1m": True,
        },
        "data_quality": {
            "one_minute_candles": len(one),
            "five_minute_candles": len(five),
            "one_minute_interval_seconds": ONE_MINUTE_SECONDS,
            "five_minute_interval_seconds": FIVE_MINUTE_SECONDS,
            "one_minute_gaps_detected": _count_gaps(one, ONE_MINUTE_SECONDS),
            "five_minute_gaps_detected": _count_gaps(five, FIVE_MINUTE_SECONDS),
            "one_minute_irregular_intervals": _count_irregular_intervals(one, ONE_MINUTE_SECONDS),
            "five_minute_irregular_intervals": _count_irregular_intervals(five, FIVE_MINUTE_SECONDS),
            "analysis_windows_must_be_contiguous": True,
            "only_closed_five_minute_candles_used": True,
            "history_is_sufficient_for_long_term_validation": len(one) >= 5000 and len(five) >= 1000,
            "note": "O tamanho do histórico não garante representatividade. Janelas com intervalos irregulares são descartadas.",
        },
        "statistics": {
            **_segment_statistics(trades, payout, stake),
            "wait_signals": wait_count,
            "skipped_windows": skipped_count,
            "overlap_blocked": overlap_blocked_count,
            "trend_unconfirmed": trend_unconfirmed_count,
            "entry_unconfirmed_or_divergent": entry_unconfirmed_count,
            "market_filter_blocked": market_filter_blocked_count,
        },
        "chronological_validation": {
            "development_sample_percent": 70,
            "validation_sample_percent": 30,
            "development": _segment_statistics(development_trades, payout, stake),
            "out_of_sample": _segment_statistics(validation_trades, payout, stake),
            "out_of_sample_trade_count": validation_count,
            "validation_quality": validation_quality,
            "minimum_validation_trades_target": MINIMUM_VALIDATION_TRADES,
            "note": (
                "Separação cronológica simples por operações concluídas. "
                "Nenhum parâmetro é otimizado automaticamente. Amostra pequena, "
                "especialmente fora da amostra, não permite concluir lucratividade."
            ),
        },
        "trades": public_trades[-100:],
        "warning": (
            "Backtest experimental. Resultados históricos não garantem desempenho futuro. "
            "Verifique extensão e qualidade dos dados, payout, latência e condições da corretora. "
            "Não use este resultado isoladamente para operar em conta real."
        ),
    }
