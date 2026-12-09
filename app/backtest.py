
from bisect import bisect_right
from datetime import datetime, timezone
from math import isfinite

from app.analysis import analyze_candles


def _timestamp(value) -> float:
    """Converte timestamp ISO ou Unix para segundos."""

    if isinstance(value, (int, float)):
        return float(value)

    text = str(value).strip()

    try:
        return float(text)
    except ValueError:
        pass

    if text.endswith("Z"):
        text = text[:-1] + "+00:00"

    parsed = datetime.fromisoformat(text)

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)

    return parsed.timestamp()


def _trend(analysis: dict) -> str:
    value = str(analysis.get("trend", "")).lower()

    if "alta" in value or "bull" in value:
        return "ALTA"

    if "baixa" in value or "bear" in value:
        return "BAIXA"

    return "INDEFINIDA"


def _validate_candles(candles: list[dict], timeframe: int):
    if len(candles) < 100:
        raise ValueError(
            "São necessários pelo menos 100 candles por período."
        )

    result = []

    for candle in candles:
        timestamp = _timestamp(candle["timestamp"])

        prices = [
            float(candle["open"]),
            float(candle["high"]),
            float(candle["low"]),
            float(candle["close"]),
        ]

        if not all(isfinite(x) and x > 0 for x in prices):
            raise ValueError("Candles contêm preços inválidos.")

        result.append({
            "timestamp": timestamp,
            "open": prices[0],
            "high": prices[1],
            "low": prices[2],
            "close": prices[3],
        })

    result.sort(key=lambda x: x["timestamp"])

    for previous, current in zip(result, result[1:]):
        if current["timestamp"] <= previous["timestamp"]:
            raise ValueError("Existem timestamps duplicados.")

    return result


def _analyze_window(candles: list[dict]) -> dict:
    return analyze_candles(candles)


def run_backtest(
    candles_1m: list[dict],
    candles_5m: list[dict],
    asset: str,
    payout: float = 0.87,
    stake: float = 10.0,
) -> dict:
    """
    Simula a estratégia de confirmação em dois tempos.

    O sinal é calculado após o fechamento do candle de 1m.
    A entrada acontece na abertura do próximo candle.
    A saída ocorre no fechamento do candle correspondente
    a cinco minutos após a entrada.

    Nenhuma operação real é executada.
    """

    if not 0 < payout <= 1:
        raise ValueError("Payout deve estar entre 0 e 1.")

    if not isfinite(stake) or stake <= 0:
        raise ValueError("Stake deve ser positiva e finita.")

    one = _validate_candles(candles_1m, 60)
    five = _validate_candles(candles_5m, 300)

    five_end_times = [
        candle["timestamp"] + 300
        for candle in five
    ]

    trades = []
    wait_count = 0
    skipped_count = 0

    # O sinal precisa de 50 candles anteriores.
    # Também precisamos de 5 candles futuros para medir o vencimento.
    for i in range(49, len(one) - 5):

        signal_candle = one[i]
        signal_close_time = signal_candle["timestamp"] + 60

        # Somente candles de 5m já fechados no instante do sinal.
        five_count = bisect_right(
            five_end_times,
            signal_close_time,
        )

        if five_count < 50:
            skipped_count += 1
            continue

        # Janela de análise de 1m.
        window_1m = one[max(0, i - 99):i + 1]

        # Janela de análise de 5m.
        window_5m = five[max(0, five_count - 100):five_count]

        try:
            analysis_1m = _analyze_window(window_1m)
            analysis_5m = _analyze_window(window_5m)

        except ValueError:
            skipped_count += 1
            continue

        trend_5m = _trend(analysis_5m)
        entry_signal = analysis_1m.get("signal", "WAIT")

        if trend_5m == "ALTA" and entry_signal == "CALL":
            final_signal = "CALL"

        elif trend_5m == "BAIXA" and entry_signal == "PUT":
            final_signal = "PUT"

        else:
            final_signal = "WAIT"

        if final_signal == "WAIT":
            wait_count += 1
            continue

        # Entrada na abertura do candle seguinte ao sinal.
        entry_candle = one[i + 1]

        # Cinco minutos completos após a entrada:
        # fechamento do quinto candle de 1m.
        expiry_candle = one[i + 5]

        entry_time = entry_candle["timestamp"]
        expiry_time = expiry_candle["timestamp"] + 60

        # Não simula operações com lacunas nos dados.
        expected_expiry = entry_time + 300

        if abs(expiry_time - expected_expiry) > 1:
            skipped_count += 1
            continue

        entry_price = entry_candle["open"]
        exit_price = expiry_candle["close"]

        tolerance = max(abs(entry_price) * 1e-8, 1e-10)

        if abs(exit_price - entry_price) <= tolerance:
            outcome = "TIE"
            profit = 0.0

        elif (
            final_signal == "CALL"
            and exit_price > entry_price
        ):
            outcome = "WIN"
            profit = stake * payout

        elif (
            final_signal == "PUT"
            and exit_price < entry_price
        ):
            outcome = "WIN"
            profit = stake * payout

        else:
            outcome = "LOSS"
            profit = -stake

        trades.append({
            "signal": final_signal,
            "outcome": outcome,
            "entry_time": datetime.fromtimestamp(
                entry_time, timezone.utc
            ).isoformat(),
            "expiry_time": datetime.fromtimestamp(
                expected_expiry, timezone.utc
            ).isoformat(),
            "entry_price": entry_price,
            "exit_price": exit_price,
            "profit": round(profit, 2),
        })

    wins = sum(t["outcome"] == "WIN" for t in trades)
    losses = sum(t["outcome"] == "LOSS" for t in trades)
    ties = sum(t["outcome"] == "TIE" for t in trades)

    decided = wins + losses
    total = len(trades)

    accuracy = (
        wins / decided * 100
        if decided else 0.0
    )

    net_profit = sum(t["profit"] for t in trades)

    break_even = 100 / (1 + payout)

    return {
        "asset": asset,
        "strategy": "dual_timeframe_confirmation",
        "periods": {
            "entry": "1m",
            "trend": "5m",
            "expiry_minutes": 5,
        },
        "simulation": {
            "payout": payout,
            "stake": stake,
            "execution_enabled": False,
            "entry_rule": "Abertura do candle seguinte ao sinal",
            "expiry_rule": "Fechamento após cinco minutos",
            "tie_rule": "Empate considerado como retorno zero",
        },
        "statistics": {
            "total_trades": total,
            "wins": wins,
            "losses": losses,
            "ties": ties,
            "wait_signals": wait_count,
            "skipped_windows": skipped_count,
            "accuracy_percent": round(accuracy, 2),
            "break_even_percent": round(break_even, 2),
            "net_profit": round(net_profit, 2),
            "gross_stake": round(total * stake, 2),
        },
        "trades": trades[-100:],
        "warning": (
            "Backtest experimental com dados históricos limitados. "
            "Não representa garantia de resultados futuros."
        ),
    }
