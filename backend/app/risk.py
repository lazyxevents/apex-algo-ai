from __future__ import annotations

from math import isfinite


def _number(value: float, default: float = 0.0) -> float:
    try:
        result = float(value)
        return result if isfinite(result) else default
    except (TypeError, ValueError):
        return default


def calculate_underlying_stop_distance(
    direction: str,
    spot: float,
    previous_low: float,
    previous_high: float,
    buffer_points: float,
    atr_points: float,
    minimum_atr_multiple: float,
) -> dict:
    """Keep the invalidation beyond recent structure and outside ordinary ATR noise."""
    spot = max(0.0, _number(spot))
    low = _number(previous_low, spot)
    high = _number(previous_high, spot)
    buffer = max(0.0, _number(buffer_points))
    atr = max(0.0, _number(atr_points))
    minimum_atr = max(0.0, _number(minimum_atr_multiple))

    if str(direction).upper() == "CE":
        structural = max(0.0, spot - low + buffer)
    elif str(direction).upper() == "PE":
        structural = max(0.0, high - spot + buffer)
    else:
        raise ValueError("direction must be CE or PE")

    atr_floor = atr * minimum_atr
    distance = max(structural, atr_floor)
    return {
        "structuralPoints": round(structural, 4),
        "atrFloorPoints": round(atr_floor, 4),
        "atrPoints": round(atr, 4),
        "minimumAtrMultiple": minimum_atr,
        "distancePoints": round(distance, 2),
    }


def calculate_option_premium_stop_distance(
    entry: float,
    delta: float,
    gamma: float,
    theta: float,
    underlying_distance: float,
    expected_hold_minutes: float,
    spread_pct: float,
    spread_multiple: float = 2.0,
) -> dict:
    """Map an underlying invalidation to premium risk using Greeks plus a spread floor."""
    entry = max(0.0, _number(entry))
    if entry <= 0:
        raise ValueError("entry premium must be positive")

    underlying_distance = max(0.0, _number(underlying_distance))
    delta_component = abs(_number(delta)) * underlying_distance
    gamma_component = 0.5 * abs(_number(gamma)) * underlying_distance ** 2
    theta_component = abs(_number(theta)) * max(1.0, _number(expected_hold_minutes, 1.0)) / 375.0
    greek_distance = delta_component + gamma_component + theta_component

    spread_points = entry * max(0.0, _number(spread_pct)) / 100.0
    spread_floor = max(0.05, spread_points * max(1.0, _number(spread_multiple, 2.0)) + max(0.05, entry * 0.001))
    distance = max(greek_distance, spread_floor)

    return {
        "deltaPoints": round(delta_component, 4),
        "gammaPoints": round(gamma_component, 4),
        "thetaPoints": round(theta_component, 4),
        "greekDistancePoints": round(greek_distance, 4),
        "spreadPoints": round(spread_points, 4),
        "spreadFloorPoints": round(spread_floor, 4),
        "distancePoints": round(distance, 2),
    }


def calculate_scalp_target_distance(
    entry: float,
    stop_distance: float,
    net_target_pct: float,
    reward_risk_ratio: float,
    minimum_target_points: float,
    maximum_target_points: float,
) -> float | None:
    """Require the configured minimum target and reward/risk; never silently compress RR."""
    entry = max(0.0, _number(entry))
    stop_distance = max(0.0, _number(stop_distance))
    percent_target = entry * max(0.0, _number(net_target_pct)) / 100.0
    rr_target = stop_distance * max(0.1, _number(reward_risk_ratio, 1.8))
    minimum_target = max(0.05, _number(minimum_target_points, 0.05))
    maximum_target = max(0.05, _number(maximum_target_points, 0.05))
    required = max(percent_target, rr_target, minimum_target)
    if required > maximum_target:
        return None
    return round(required, 2)



def calculate_profit_protecting_trailing_stop(
    entry: float,
    current_price: float,
    target: float,
    current_stop: float,
    activation_progress: float = 0.65,
    lock_fraction: float = 0.60,
) -> float:
    """Trail after meaningful progress and retain a fraction of the best move."""
    entry = max(0.0, _number(entry))
    current_price = max(0.0, _number(current_price))
    target = max(0.0, _number(target))
    current_stop = max(0.0, _number(current_stop))
    reward_distance = target - entry
    if entry <= 0 or reward_distance <= 0:
        return round(current_stop, 2)

    progress = (current_price - entry) / reward_distance
    activation = min(1.0, max(0.0, _number(activation_progress, 0.65)))
    fraction = min(0.95, max(0.0, _number(lock_fraction, 0.60)))
    if progress < activation:
        return round(current_stop, 2)

    favorable_move = max(0.0, current_price - entry)
    candidate = entry + favorable_move * fraction
    return round(max(current_stop, min(target, candidate)), 2)


def calculate_execution_learning_penalties(meta: dict, status: str, net_pnl: float) -> dict:
    """Small, bounded learning penalties for repeatable execution-quality failures."""
    entry = max(0.0, _number(meta.get("entryPremium") or meta.get("entry")))
    spread_points = entry * max(0.0, _number(meta.get("spreadPct"))) / 100.0
    duration = meta.get("holdingSeconds")
    try:
        duration = float(duration) if duration is not None else None
    except (TypeError, ValueError):
        duration = None
    exit_slippage = max(0.0, _number(meta.get("exitSlippagePoints")))
    gross_pnl = _number(meta.get("grossPnl"))
    status = str(status or "").upper()

    fast_stop_penalty = -0.15 if status == "STOPPED" and duration is not None and duration <= 5 else 0.0
    slippage_penalty = (
        -0.20 if status == "STOPPED"
        and exit_slippage > max(spread_points * 2.0, entry * 0.005)
        else 0.0
    )
    cost_erosion_penalty = -0.10 if gross_pnl > 0 and _number(net_pnl) < 0 else 0.0
    return {
        "fastStopPenalty": fast_stop_penalty,
        "slippagePenalty": slippage_penalty,
        "costErosionPenalty": cost_erosion_penalty,
        "total": round(fast_stop_penalty + slippage_penalty + cost_erosion_penalty, 4),
    }
