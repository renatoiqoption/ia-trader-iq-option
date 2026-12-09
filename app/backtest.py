
from bisect import bisect_right
from datetime import datetime, timezone
from math import isfinite

from app.analysis import analyze_candles


EXPIRY_MINUTES = 5
EXPIRY_SECONDS = EXPIRY_MINUTES * 60
ONE_MINUTE_SECONDS = 60
FIVE_MINUTE_SECONDS = 300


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
    value = str(
        analysis.get("trend", "")
    ).lower()

    if "alta" in value or "bull" in value:
        return "ALTA"

    if "baixa" in value or "bear" in value:
        return "BAIXA"

    return "INDEFINIDA"


def _validate_candles(
    candles: list[dict],
    minimum: int = 100,
) -> list[dict]:
    """Valida OHLC, timestamps e ordenação dos candles."""

    if len(candles) < minimum:
        raise ValueError(
            f"São necessários pelo menos {minimum} candles."
        )

    result = []

    for index, candle in enumerate(candles):
        try:
            timestamp = _timestamp(candle["timestamp"])

            prices = {
                "open": float(candle["open"]),
                "high": float(candle["high"]),
                "low": float(candle["low"]),
                "close": float(candle["close"]),
            }

        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(
                f"Candle inválido na posição {index}."
            ) from exc

        if not isfinite(timestamp):
            raise ValueError("Timestamp inválido.")

        if not all(
            isfinite(value) and value > 0
            for value in prices.values()
        ):
            raise ValueError(
                f"Preços inválidos no candle {index}."
            )

        if prices["high"] < max(
            prices["open"],
            prices["close"],
            prices["low"],
        ):
            raise ValueError(
                f"Máxima incompatível no candle {index}."
            )

        if prices["low"] > min(
            prices["open"],
            prices["close"],
            prices["high"],
        ):
            raise ValueError(
                f"Mínima incompatível no candle {index}."
            )

        result.append({
            "timestamp": timestamp,
            **prices,
        })

    result.sort(key=lambda item: item["timestamp"])

    for previous, current in zip(result, result[1:]):
        if current["timestamp"] <= previous["timestamp"]:
            raise ValueError(
                "Existem timestamps duplicados ou fora de ordem."
            )

    return result


def _analyze_window(candles: list[dict]) -> dict:
    return analyze_candles(candles)


def _format_time(timestamp: float) -> str:
    return datetime.fromtimestamp(
        timestamp,
        timezone.utc,
    ).isoformat()


def _trade_statistics(trades: list[dict], payout: float, stake: float):
    wins = sum(t["outcome"] == "WIN" for t in trades)
    losses = sum(t["outcome"] == "LOSS" for t in trades)
    ties = sum(t["outcome"] == "TIE" for t in trades)

    decided = wins + losses

    accuracy = (
        wins / decided * 100
        if decided else 0.0
    )

    net_profit = sum(t["profit"] for t in trades)

    gross_wins = sum(
        t["profit"] for t in trades
        if t["outcome"] == "WIN"
    )

    gross_losses = abs(sum(
        t["profit"] for t in trades
        if t["outcome"] == "LOSS"
    ))

    profit_factor = (
        gross_wins / gross_losses
        if gross_losses > 0 else None
    )

    equity = 0.0
    peak = 0.0
    max_drawdown = 0.0

    for trade in trades:
        equity += trade["profit"]
        peak = max(peak, equity)
        drawdown = peak - equity
        max_drawdown = max(max_drawdown, drawdown)

    break_even = 100 / (1 + payout)

    return {
        "total_trades": len(trades),
        "wins": wins,
        "losses": losses,
        "ties": ties,
        "accuracy_percent": round(accuracy, 2),
        "break_even_percent": round(break_even, 2),
        "net_profit": round(net_profit, 2),
        "gross_wins": round(gross_wins, 2),
        "gross_losses": round(gross_losses, 2),
        "profit_factor": (
            round(profit_factor, 3)
            if profit_factor is not None else None
        ),
        "max_drawdown": round(max_drawdown, 2),
        "gross_stake": round(
            len(trades) * stake,
            2,
        ),
    }


def _direction_statistics(
    trades: list[dict],
    direction: str,
    payout: float,
    stake: float,
):
    selected = [
        trade for trade in trades
        if trade["signal"] == direction
    ]

    return _trade_statistics(
        selected,
        payout,
        stake,
    )


def _hourly_statistics(
    trades: list[dict],
    payout: float,
    stake: float,
):
    grouped = {}

    for trade in trades:
        hour = datetime.fromtimestamp(
            trade["entry_timestamp"],
            timezone.utc,
        ).strftime("%H:00 UTC")

        grouped.setdefault(hour, []).append(trade)

    result = {}

    for hour, hour_trades in sorted(grouped.items()):
        result[hour] = _trade_statistics(
            hour_trades,
            payout,
            stake,
        )

    return result


def _segment_statistics(
    trades: list[dict],
    payout: float,
    stake: float,
):
    return {
        "overall": _trade_statistics(
            trades,
            payout,
            stake,
        ),
        "call": _direction_statistics(
            trades,
            "CALL",
            payout,
            stake,
        ),
        "put": _direction_statistics(
            trades,
            "PUT",
            payout,
            stake,
        ),
        "by_hour_utc": _hourly_statistics(
            trades,
            payout,
            stake,
        ),
    }


def run_backtest(
    candles_1m: list[dict],
    candles_5m: list[dict],
    asset: str,
    payout: float = 0.87,
    stake: float = 10.0,
) -> dict:
    """
    Simula a estratégia de confirmação em dois tempos.

    Regras:
    - Tendência identificada em 5m.
    - Entrada confirmada em 1m.
    - Entrada na abertura do candle seguinte ao sinal.
    - Vencimento no fechamento de cinco minutos.
    - Uma única operação aberta por ativo.
    - Sem execução de operações reais.
    """

    if not isfinite(payout) or not 0 < payout <= 1:
        raise ValueError(
            "Payout deve estar entre 0 e 1."
        )

    if not isfinite(stake) or stake <= 0:
        raise ValueError(
            "Stake deve ser positiva e finita."
        )

    one = _validate_candles(candles_1m)
    five = _validate_candles(candles_5m)

    one_times = [
        candle["timestamp"]
        for candle in one
    ]

    five_end_times = [
        candle["timestamp"] + FIVE_MINUTE_SECONDS
        for candle in five
    ]

    trades = []

    wait_count = 0
    skipped_count = 0
    overlap_blocked_count = 0

    next_available_time = 0.0

    # Precisamos de 50 candles anteriores para indicadores
    # e de cinco candles posteriores para medir o vencimento.
    for i in range(49, len(one) - 5):

        signal_candle = one[i]

        signal_close_time = (
            signal_candle["timestamp"]
            + ONE_MINUTE_SECONDS
        )

        # Não permite nova entrada enquanto a anterior
        # ainda estiver aberta.
        if signal_close_time < next_available_time:
            overlap_blocked_count += 1
            continue

        # Localiza apenas candles de 5m já encerrados.
        five_count = bisect_right(
            five_end_times,
            signal_close_time,
        )

        if five_count < 50:
            skipped_count += 1
            continue

        window_1m = one[max(0, i - 99):i + 1]

        window_5m = five[
            max(0, five_count - 100):five_count
        ]

        try:
            analysis_1m = _analyze_window(window_1m)
            analysis_5m = _analyze_window(window_5m)

        except ValueError:
            skipped_count += 1
            continue

        trend_5m = _trend(analysis_5m)

        entry_signal = str(
            analysis_1m.get("signal", "WAIT")
        ).upper()

        if trend_5m == "ALTA" and entry_signal == "CALL":
            final_signal = "CALL"

        elif trend_5m == "BAIXA" and entry_signal == "PUT":
            final_signal = "PUT"

        else:
            final_signal = "WAIT"

        if final_signal == "WAIT":
            wait_count += 1
            continue

        # Entrada na abertura do candle seguinte.
        entry_candle = one[i + 1]

        # O vencimento ocorre no fechamento do quinto
        # candle contado a partir da entrada.
        expiry_candle = one[i + 5]

        entry_time = entry_candle["timestamp"]

        expiry_time = (
            expiry_candle["timestamp"]
            + ONE_MINUTE_SECONDS
        )

        expected_expiry = (
            entry_time + EXPIRY_SECONDS
        )

        # Rejeita lacunas de dados.
        if abs(expiry_time - expected_expiry) > 1:
            skipped_count += 1
            continue

        # Não utiliza candles que não sejam cronologicamente
        # consecutivos no período da operação.
        entry_index = i + 1

        expected_times = [
            entry_time + (j * ONE_MINUTE_SECONDS)
            for j in range(5)
        ]

        actual_times = [
            one[j]["timestamp"]
            for j in range(entry_index, entry_index + 5)
        ]

        if actual_times != expected_times:
            skipped_count += 1
            continue

        entry_price = entry_candle["open"]
        exit_price = expiry_candle["close"]

        tolerance = max(
            abs(entry_price) * 1e-8,
            1e-10,
        )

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
            "entry_time": _format_time(entry_time),
            "expiry_time": _format_time(expected_expiry),
            "entry_timestamp": entry_time,
            "entry_price": entry_price,
            "exit_price": exit_price,
            "profit": round(profit, 2),
        })

        # Próxima entrada somente após o vencimento.
        next_available_time = expected_expiry

    # Separa cronologicamente 70% para amostra inicial
    # e 30% para validação fora da amostra.
    if trades:
        split_index = int(len(trades) * 0.70)

        if split_index == 0:
            split_index = 1

        development_trades = trades[:split_index]
        validation_trades = trades[split_index:]

    else:
        development_trades = []
        validation_trades = []

    # Remove timestamps internos da apresentação.
    public_trades = [
        {
            key: value
            for key, value in trade.items()
            if key != "entry_timestamp"
        }
        for trade in trades
    ]

    return {
        "asset": asset,
        "strategy": "dual_timeframe_confirmation_v0.7",
        "periods": {
            "entry": "1m",
            "trend": "5m",
            "expiry_minutes": EXPIRY_MINUTES,
        },
        "simulation": {
            "payout": payout,
            "stake": stake,
            "execution_enabled": False,
            "entry_rule": (
                "Abertura do candle seguinte ao sinal."
            ),
            "expiry_rule": (
                "Fechamento do quinto candle de 1m após a entrada."
            ),
            "overlapping_trades": False,
            "tie_rule": (
                "Empate considerado como retorno zero."
            ),
        },
        "statistics": {
            **_segment_statistics(
                trades,
                payout,
                stake,
            ),
            "wait_signals": wait_count,
            "skipped_windows": skipped_count,
            "overlap_blocked": overlap_blocked_count,
        },
        "chronological_validation": {
            "development_sample_percent": 70,
            "validation_sample_percent": 30,
            "development": _segment_statistics(
                development_trades,
                payout,
                stake,
            ),
            "out_of_sample": _segment_statistics(
                validation_trades,
                payout,
                stake,
            ),
            "note": (
                "Separação cronológica. Os parâmetros da estratégia "
                "não foram treinados nem ajustados automaticamente."
            ),
        },
        "trades": public_trades[-100:],
        "warning": (
            "Backtest experimental. A amostra fora do período inicial "
            "não garante desempenho futuro. Verifique dados, payout, "
            "execução, latência e condições da corretora."
        ),
    }
