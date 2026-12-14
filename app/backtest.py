from bisect import bisect_right
from datetime import datetime, timezone
from math import isfinite
from typing import Any

from app.analysis import analyze_candles

STRATEGY_VERSION_A = "strategy_A_dual_timeframe_v0.18.0"
STRATEGY_VERSION_B = "strategy_B_rsi40_60_confirmations4_v0.18.0"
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



def _diagnostic_snapshot(analysis_1m: dict, analysis_5m: dict) -> dict:
    """Captura o contexto técnico no instante do sinal, sem alterar a entrada."""
    indicators_1m = analysis_1m.get("indicators", {})
    indicators_5m = analysis_5m.get("indicators", {})
    filters_1m = analysis_1m.get("filters", {})
    filters_5m = analysis_5m.get("filters", {})
    confirmations_1m = analysis_1m.get("confirmations", {})
    confirmations_5m = analysis_5m.get("confirmations", {})

    rsi_value = indicators_1m.get("rsi_14")
    if rsi_value is None:
        rsi_band = "indisponivel"
    elif rsi_value < 40:
        rsi_band = "abaixo_40"
    elif rsi_value < 50:
        rsi_band = "40_a_50"
    elif rsi_value < 60:
        rsi_band = "50_a_60"
    elif rsi_value < 70:
        rsi_band = "60_a_70"
    else:
        rsi_band = "70_ou_mais"

    atr_percent = indicators_1m.get("atr_percent")
    if atr_percent is None:
        volatility_band = "indisponivel"
    elif atr_percent < 0.002:
        volatility_band = "baixa"
    elif atr_percent < 0.01:
        volatility_band = "moderada"
    else:
        volatility_band = "alta"

    return {
        "trend_5m": analysis_5m.get("trend_direction", "INDEFINIDA"),
        "signal_1m": analysis_1m.get("signal", "WAIT"),
        "rsi_1m": rsi_value,
        "rsi_band_1m": rsi_band,
        "atr_percent_1m": atr_percent,
        "volatility_band_1m": volatility_band,
        "consolidation_1m": filters_1m.get("consolidation", {}).get("is_consolidating"),
        "consolidation_5m": filters_5m.get("consolidation", {}).get("is_consolidating"),
        "market_conditions_ok_1m": filters_1m.get("market_conditions_ok"),
        "market_conditions_ok_5m": filters_5m.get("market_conditions_ok"),
        "confirmations_1m": confirmations_1m.get("aligned"),
        "confirmations_5m": confirmations_5m.get("aligned"),
        "ema_9_1m": indicators_1m.get("ema_9"),
        "ema_21_1m": indicators_1m.get("ema_21"),
        "macd_histogram_1m": indicators_1m.get("macd_histogram"),
        "atr_percent_5m": indicators_5m.get("atr_percent"),
    }


def _diagnostic_breakdown(trades: list[dict]) -> dict:
    """Agrupa resultados por fatores observados; não implica causalidade."""
    dimensions = {
        "direction": lambda t: t.get("signal", "unknown"),
        "trend_5m": lambda t: t.get("diagnostic", {}).get("trend_5m", "unknown"),
        "rsi_band_1m": lambda t: t.get("diagnostic", {}).get("rsi_band_1m", "unknown"),
        "volatility_1m": lambda t: t.get("diagnostic", {}).get("volatility_band_1m", "unknown"),
        "consolidation_1m": lambda t: str(t.get("diagnostic", {}).get("consolidation_1m", "unknown")),
        "confirmations_1m": lambda t: str(t.get("diagnostic", {}).get("confirmations_1m", "unknown")),
    }
    result = {}
    for dimension, key_fn in dimensions.items():
        buckets = {}
        for trade in trades:
            key = str(key_fn(trade))
            buckets.setdefault(key, []).append(trade)
        rows = []
        for key, items in sorted(buckets.items()):
            wins = sum(item["outcome"] == "WIN" for item in items)
            losses = sum(item["outcome"] == "LOSS" for item in items)
            decided = wins + losses
            rows.append({
                "group": key, "trades": len(items), "wins": wins, "losses": losses,
                "accuracy_percent": round(wins / decided * 100, 2) if decided else 0.0,
                "net_profit": round(sum(item["profit"] for item in items), 2),
            })
        result[dimension] = rows
    return result




CONDITION_LAB_MIN_DEVELOPMENT_TRADES = 20
CONDITION_LAB_MIN_OOS_TRADES = 30


def _condition_matches(trade: dict, condition: str) -> bool:
    diagnostic = trade.get("diagnostic", {})
    rsi_band = diagnostic.get("rsi_band_1m")
    confirmations = diagnostic.get("confirmations_1m")
    rules = {
        "rsi_40_60": lambda: rsi_band in ("40_a_50", "50_a_60"),
        "rsi_below_50": lambda: rsi_band in ("abaixo_40", "40_a_50"),
        "confirmations_4_of_4": lambda: confirmations == 4,
        "rsi_40_60_and_confirmations_4": lambda: (
            rsi_band in ("40_a_50", "50_a_60") and confirmations == 4
        ),
        "rsi_below_60_and_confirmations_4": lambda: (
            rsi_band in ("abaixo_40", "40_a_50", "50_a_60")
            and confirmations == 4
        ),
    }
    return bool(rules[condition]())


def build_condition_lab(trades: list[dict], payout: float, stake: float) -> dict:
    """Compara filtros predefinidos nos blocos cronológicos, sem otimizar a estratégia."""
    split = int(len(trades) * 0.70)
    if trades and split == 0:
        split = 1
    development = trades[:split]
    oos = trades[split:]

    definitions = [
        ("rsi_40_60", "RSI 1m entre 40 e 60"),
        ("rsi_below_50", "RSI 1m abaixo de 50"),
        ("confirmations_4_of_4", "4 de 4 confirmações em 1m"),
        ("rsi_40_60_and_confirmations_4", "RSI 40–60 + 4/4 confirmações"),
        ("rsi_below_60_and_confirmations_4", "RSI abaixo de 60 + 4/4 confirmações"),
    ]
    candidates = []
    for key, label in definitions:
        dev_items = [t for t in development if _condition_matches(t, key)]
        oos_items = [t for t in oos if _condition_matches(t, key)]
        dev_stats = _trade_statistics(dev_items, payout, stake)
        oos_stats = _trade_statistics(oos_items, payout, stake)
        if len(dev_items) < CONDITION_LAB_MIN_DEVELOPMENT_TRADES:
            status = "amostra_desenvolvimento_insuficiente"
        elif len(oos_items) < CONDITION_LAB_MIN_OOS_TRADES:
            status = "aguardando_amostra_oos"
        else:
            status = "amostra_minima_atingida"
        candidates.append({
            "id": key,
            "condition": label,
            "development": dev_stats,
            "out_of_sample": oos_stats,
            "status": status,
            "minimum_development_trades": CONDITION_LAB_MIN_DEVELOPMENT_TRADES,
            "minimum_oos_trades": CONDITION_LAB_MIN_OOS_TRADES,
        })

    return {
        "method": (
            "Filtros definidos previamente e aplicados somente aos sinais da estratégia atual. "
            "A seleção é descritiva; nenhum indicador, entrada ou ordem foi alterado."
        ),
        "development_sample_percent": 70,
        "out_of_sample_sample_percent": 30,
        "candidates": candidates,
        "warning": (
            "Não escolha um filtro pelo melhor resultado isolado. Compare desenvolvimento e OOS, "
            "exija amostra suficiente e confirme em novos dados ainda não observados."
        ),
    }



def _temporal_stability(trades: list[dict], payout: float, stake: float) -> dict:
    """Mede estabilidade temporal dos trades concluídos em UTC, sem selecionar parâmetros."""
    ordered = sorted(trades, key=lambda item: float(item.get("entry_timestamp", 0) or 0))
    weekly: dict[str, list[dict]] = {}
    weekdays: dict[str, list[dict]] = {}
    equity = peak = max_drawdown = 0.0
    max_win_streak = max_loss_streak = 0
    streak_type = "none"
    streak_length = 0

    for trade in ordered:
        timestamp = float(trade.get("entry_timestamp", 0) or 0)
        dt = datetime.fromtimestamp(timestamp, tz=timezone.utc)
        iso = dt.isocalendar()
        week_key = f"{iso.year}-W{iso.week:02d}"
        weekday_key = dt.strftime("%A")
        weekly.setdefault(week_key, []).append(trade)
        weekdays.setdefault(weekday_key, []).append(trade)

        equity += float(trade.get("profit", 0.0) or 0.0)
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, peak - equity)

        outcome = str(trade.get("outcome", "")).upper()
        if outcome in ("WIN", "LOSS"):
            if streak_type == outcome:
                streak_length += 1
            else:
                streak_type, streak_length = outcome, 1
            if outcome == "WIN":
                max_win_streak = max(max_win_streak, streak_length)
            else:
                max_loss_streak = max(max_loss_streak, streak_length)
        else:
            streak_type, streak_length = "TIE", 0

    def summarize(groups: dict[str, list[dict]], keys: list[str]) -> list[dict]:
        rows = []
        for key in keys:
            items = groups[key]
            stats = _trade_statistics(items, payout, stake)
            running = high = drawdown = 0.0
            for item in items:
                running += float(item.get("profit", 0.0) or 0.0)
                high = max(high, running)
                drawdown = max(drawdown, high - running)
            rows.append({
                "period": key, "total_trades": stats["total_trades"],
                "wins": stats["wins"], "losses": stats["losses"],
                "accuracy_percent": stats["accuracy_percent"],
                "net_profit": stats["net_profit"],
                "profit_factor": stats["profit_factor"],
                "max_drawdown": round(drawdown, 2),
                "sample_status": "amostra_minima" if stats["total_trades"] >= 20 else "amostra_pequena",
            })
        return rows

    week_keys = sorted(weekly)
    weekday_order = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    weekday_names = {"Monday": "Segunda", "Tuesday": "Terça", "Wednesday": "Quarta",
                     "Thursday": "Quinta", "Friday": "Sexta", "Saturday": "Sábado", "Sunday": "Domingo"}
    weekday_rows = summarize(weekdays, [day for day in weekday_order if day in weekdays])
    for row in weekday_rows:
        row["period"] = weekday_names.get(row["period"], row["period"])

    profitable = sum(sum(float(t.get("profit", 0.0) or 0.0) for t in weekly[k]) > 0 for k in week_keys)
    losing = sum(sum(float(t.get("profit", 0.0) or 0.0) for t in weekly[k]) < 0 for k in week_keys)
    return {
        "method": "Agrupamento retrospectivo por semana ISO UTC e dia da semana; não implica causalidade nem prevê resultados.",
        "total_trades": len(ordered), "weeks_observed": len(week_keys),
        "profitable_weeks": profitable, "losing_weeks": losing,
        "flat_weeks": len(week_keys) - profitable - losing,
        "profitable_weeks_percent": round(profitable / len(week_keys) * 100, 2) if week_keys else 0.0,
        "overall_max_drawdown": round(max_drawdown, 2),
        "weekly": summarize(weekly, week_keys), "weekdays": weekday_rows,
        "streaks": {"max_consecutive_wins": max_win_streak,
                    "max_consecutive_losses": max_loss_streak,
                    "current_streak_type": streak_type, "current_streak_length": streak_length},
        "minimum_trades_per_period_for_descriptive_status": 20,
        "warning": "Períodos com menos de 20 operações são amostra pequena. Resultados positivos não comprovam vantagem futura.",
    }

def run_backtest(
    candles_1m: list[dict],
    candles_5m: list[dict],
    asset: str,
    payout: float = 0.87,
    stake: float = 10.0,
    strategy_variant: str = "A",
) -> dict:
    """
    Backtest comparável: A mantém a regra original; B adiciona RSI 40–60 e 4/4 confirmações em 1m. Mantém confirmação em 5m e entrada em 1m.
    Só usa candles fechados, descarta janelas com lacunas, não permite
    operações sobrepostas e nunca envia ordens à corretora.
    """
    strategy_variant = str(strategy_variant).strip().upper()
    if strategy_variant not in ("A", "B"):
        raise ValueError("strategy_variant deve ser A ou B.")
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
    strategy_filter_blocked_count = 0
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

        # Estratégia B é uma variante independente: mantém todas as regras
        # da A e acrescenta dois filtros de entrada previamente definidos.
        if strategy_variant == "B":
            indicators_1m = analysis_1m.get("indicators", {})
            confirmations_1m = analysis_1m.get("confirmations", {})
            rsi_1m = indicators_1m.get("rsi_14")
            aligned_1m = confirmations_1m.get("aligned")
            if rsi_1m is None or not 40 <= float(rsi_1m) <= 60 or aligned_1m != 4:
                strategy_filter_blocked_count += 1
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
            "diagnostic": _diagnostic_snapshot(analysis_1m, analysis_5m),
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
        "strategy": STRATEGY_VERSION_A if strategy_variant == "A" else STRATEGY_VERSION_B,
        "strategy_variant": strategy_variant,
        "strategy_rules": ({
            "base": "Estratégia A original: confirmação 5m + sinal alinhado 1m; filtros de mercado nos dois períodos.",
            "additional_entry_filters": [],
        } if strategy_variant == "A" else {
            "base": "Mesmas regras-base da estratégia A.",
            "additional_entry_filters": ["RSI 1m entre 40 e 60, inclusive", "4 de 4 confirmações alinhadas em 1m"],
        }),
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
            "strategy_filter_blocked": strategy_filter_blocked_count,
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
        "diagnostics": _diagnostic_breakdown(trades),
        "condition_lab": build_condition_lab(trades, payout, stake),
        "temporal_stability": _temporal_stability(trades, payout, stake),
        "diagnostic_note": (
            "Associações descritivas dos fatores observados nos sinais concluídos; "
            "não demonstram causalidade nem validam vantagem estatística."
        ),
        "warning": (
            "Backtest experimental. Resultados históricos não garantem desempenho futuro. "
            "Verifique extensão e qualidade dos dados, payout, latência e condições da corretora. "
            "Não use este resultado isoladamente para operar em conta real."
        ),
    }


def run_backtest_comparison(
    candles_1m: list[dict],
    candles_5m: list[dict],
    asset: str,
    payout: float = 0.87,
    stake: float = 10.0,
) -> dict:
    """Executa A e B nos mesmos candles, parâmetros e janela cronológica."""
    result_a = run_backtest(candles_1m, candles_5m, asset, payout, stake, "A")
    result_b = run_backtest(candles_1m, candles_5m, asset, payout, stake, "B")

    def extract(result: dict) -> dict:
        overall = result["statistics"]["overall"]
        validation = result["chronological_validation"]
        oos = validation["out_of_sample"]["overall"]
        return {
            "strategy": result["strategy"],
            "rules": result["strategy_rules"],
            "overall": overall,
            "development": validation["development"]["overall"],
            "out_of_sample": oos,
            "validation_quality": validation["validation_quality"],
            "trade_count": overall["total_trades"],
            "blocked_by_extra_filters": result["statistics"]["strategy_filter_blocked"],
        }

    a, b = extract(result_a), extract(result_b)
    return {
        "asset": asset,
        "method": "Comparação pareada: mesmos candles, mesmo período, payout, stake, expiração e divisão cronológica 70/30. A não é alterada; B adiciona RSI 40–60 e 4/4 confirmações em 1m.",
        "strategy_a": a,
        "strategy_b": b,
        "difference_b_minus_a": {
            "trades": b["trade_count"] - a["trade_count"],
            "overall_net_profit": round(b["overall"]["net_profit"] - a["overall"]["net_profit"], 2),
            "overall_accuracy_percentage_points": round(b["overall"]["accuracy_percent"] - a["overall"]["accuracy_percent"], 2),
            "oos_net_profit": round(b["out_of_sample"]["net_profit"] - a["out_of_sample"]["net_profit"], 2),
            "oos_accuracy_percentage_points": round(b["out_of_sample"]["accuracy_percent"] - a["out_of_sample"]["accuracy_percent"], 2),
        },
        "warning": "Amostras OOS pequenas não comprovam vantagem. Não há otimização automática. Resultados históricos não garantem desempenho futuro.",
        "execution_enabled": False,
    }
