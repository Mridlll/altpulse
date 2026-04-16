"""
Trigger computation engine.

Accepts per-symbol data dicts (klines, funding, OI, L/S, taker, spot)
and returns a trigger-flag dict + UP_SCORE / DOWN_SCORE.
"""

import math
import logging
from . import config as cfg

log = logging.getLogger("altpulse.triggers")


# ---------------------------------------------------------------------------
# Low-level indicator helpers
# ---------------------------------------------------------------------------

def pct(a: float, b: float) -> float:
    if a == 0:
        return 0.0
    return ((b - a) / abs(a)) * 100.0


def compute_atr(candles: list[dict], period: int = 14) -> list[float]:
    if len(candles) < period + 1:
        return []
    trs = []
    for i in range(1, len(candles)):
        h, l, pc = candles[i]["high"], candles[i]["low"], candles[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    atr_vals = []
    for i in range(period - 1, len(trs)):
        atr_vals.append(sum(trs[i - period + 1 : i + 1]) / period)
    return atr_vals


def compute_bollinger_width(candles: list[dict], period: int = 20) -> list[float]:
    if len(candles) < period:
        return []
    closes = [c["close"] for c in candles]
    widths = []
    for i in range(period - 1, len(closes)):
        window = closes[i - period + 1 : i + 1]
        sma = sum(window) / period
        if sma == 0:
            widths.append(0)
            continue
        var = sum((x - sma) ** 2 for x in window) / period
        std = math.sqrt(var)
        widths.append((4 * std / sma) * 100)
    return widths


def compute_rsi(candles: list[dict], period: int = 14) -> float:
    """Wilder's RSI on close. Returns last value or 50 if insufficient data."""
    if len(candles) < period + 1:
        return 50.0
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        d = candles[i]["close"] - candles[i - 1]["close"]
        if d >= 0:
            gains += d
        else:
            losses -= d
    avg_g = gains / period
    avg_l = losses / period
    for i in range(period + 1, len(candles)):
        d = candles[i]["close"] - candles[i - 1]["close"]
        g = d if d > 0 else 0.0
        l = -d if d < 0 else 0.0
        avg_g = (avg_g * (period - 1) + g) / period
        avg_l = (avg_l * (period - 1) + l) / period
    if avg_l == 0:
        return 100.0
    rs = avg_g / avg_l
    return 100.0 - (100.0 / (1.0 + rs))


def compute_price_range(candles: list[dict]) -> float:
    if not candles:
        return 0.0
    h = max(c["high"] for c in candles)
    l = min(c["low"] for c in candles)
    if l == 0:
        return 0.0
    return (h - l) / l * 100


def compute_volume_profile(candles: list[dict]):
    """Return (avg_quote_vol, vol_change_pct, consecutive_declining_count)."""
    if not candles or len(candles) < 4:
        return 0, 0, 0
    vols = [c["quote_vol"] for c in candles]
    avg = sum(vols) / len(vols)
    half = len(vols) // 2
    first_avg = sum(vols[:half]) / max(half, 1)
    second_avg = sum(vols[half:]) / max(len(vols) - half, 1)
    change = pct(first_avg, second_avg)
    declining = 0
    for i in range(len(vols) - 1, 0, -1):
        if vols[i] < vols[i - 1]:
            declining += 1
        else:
            break
    return avg, change, declining


# ---------------------------------------------------------------------------
# Main trigger computation -- operates on 1h candles (short-term, smoothed)
# and 1h supplementary data (funding, OI, LS, taker, spot)
# ---------------------------------------------------------------------------

def _compute_kline_triggers(candles: list[dict]) -> dict:
    """Triggers derived from 1-hour kline data.

    6-bar lookback (= 6 hours) for pre-signal window so single wicks average
    into hourly closes. ATR(14) and BB(20) use the full buffer (14h / 20h).
    """
    triggers: dict = {}

    if len(candles) < 20:
        return triggers

    # Last 6 bars (6h) as the "pre-signal" window for volume / range
    pre = candles[-6:]

    # -- Volume --
    _, vol_change, vol_decline = compute_volume_profile(pre)
    triggers["vol_change_pct"] = vol_change
    triggers["vol_declining"] = vol_change < -20
    triggers["vol_compressing"] = vol_change < -30
    triggers["vol_building"] = vol_change > 20

    # -- Taker buy % from kline data --
    tbp = [c["taker_buy_quote"] / c["quote_vol"] * 100
           for c in pre if c["quote_vol"] > 0]
    triggers["taker_buy_pct_avg"] = sum(tbp) / len(tbp) if tbp else 50
    triggers["taker_buy_imbalance"] = abs(triggers["taker_buy_pct_avg"] - 50) > 5

    # -- ATR compression (use full buffer) --
    atr_vals = compute_atr(candles, 14)
    if len(atr_vals) >= 10:
        half = len(atr_vals) // 2
        early = sum(atr_vals[:half]) / half
        late = sum(atr_vals[half:]) / (len(atr_vals) - half)
        chg = pct(early, late) if early > 0 else 0
        triggers["atr_change_pct"] = chg
        triggers["atr_compressing"] = chg < -5
    else:
        triggers["atr_change_pct"] = 0
        triggers["atr_compressing"] = False

    # -- Bollinger Band squeeze --
    bb_w = compute_bollinger_width(candles, 20)
    if len(bb_w) >= 6:
        half = len(bb_w) // 2
        early = sum(bb_w[:half]) / half
        late = sum(bb_w[half:]) / (len(bb_w) - half)
        chg = pct(early, late) if early > 0 else 0
        triggers["bb_width_change_pct"] = chg
        triggers["bb_narrowing"] = chg < -5
        triggers["bb_width_latest"] = bb_w[-1]
    else:
        triggers["bb_width_change_pct"] = 0
        triggers["bb_narrowing"] = False
        triggers["bb_width_latest"] = 0

    # -- Price range compression (N bars in 1h units: 6h/12h/24h) --
    for bars, label in [(6, "6h"), (12, "12h"), (24, "24h")]:
        window = candles[-bars:] if len(candles) >= bars else candles
        triggers[f"price_range_{label}_pct"] = compute_price_range(window)

    # -- Tight-range (consolidation) on 1h bars; widen threshold since
    # hourly bars have larger range than 15m (use 3% instead of 1.5%).
    tight = sum(1 for c in pre if c["low"] > 0 and (c["high"] - c["low"]) / c["low"] * 100 < 3.0)
    triggers["tight_range_bars"] = tight
    triggers["was_consolidating"] = tight > len(pre) * 0.5

    # Store last close for reference
    triggers["last_close"] = candles[-1]["close"]

    # RSI(14) on 1h closes (keeps the 'rsi_15m' key for downstream compat)
    triggers["rsi_15m"] = compute_rsi(candles, 14)

    # Flush-reversal indicators on 1h: deep oversold OR >12% drop in last 6h
    # + long lower wick on latest bar.
    last = candles[-1]
    last_range = last["high"] - last["low"]
    upper_half_close = last_range > 0 and (last["close"] - last["low"]) / last_range > 0.5
    last6 = candles[-6:]
    highest = max(c["high"] for c in last6)
    drop_pct = pct(highest, last["close"]) if highest > 0 else 0.0
    triggers["rsi_15m_oversold"] = triggers["rsi_15m"] < 25
    triggers["capitulation_drop"] = drop_pct < -12
    triggers["long_lower_wick"] = upper_half_close

    return triggers


def _compute_funding_triggers(funding_data: list[dict]) -> dict:
    triggers: dict = {}
    if not funding_data or not isinstance(funding_data, list) or len(funding_data) == 0:
        for k in ["funding_avg", "funding_last"]:
            triggers[k] = 0
        for k in [
            "funding_extreme_pos", "funding_extreme_neg",
            "funding_very_extreme_pos", "funding_very_extreme_neg",
            "funding_trending_up", "funding_trending_down", "funding_sign_flip",
        ]:
            triggers[k] = False
        return triggers

    rates = [float(f["fundingRate"]) for f in funding_data]
    triggers["funding_avg"] = sum(rates) / len(rates)
    triggers["funding_last"] = rates[-1]
    triggers["funding_extreme_pos"] = any(r > 0.0005 for r in rates)
    triggers["funding_extreme_neg"] = any(r < -0.0005 for r in rates)
    triggers["funding_very_extreme_pos"] = any(r > 0.001 for r in rates)
    triggers["funding_very_extreme_neg"] = any(r < -0.001 for r in rates)

    if len(rates) >= 2:
        h = len(rates) // 2
        early = sum(rates[:h]) / h
        late = sum(rates[h:]) / (len(rates) - h)
        triggers["funding_trending_up"] = late > early + 0.0001
        triggers["funding_trending_down"] = late < early - 0.0001
        triggers["funding_sign_flip"] = (early > 0 and late < 0) or (early < 0 and late > 0)
    else:
        triggers["funding_trending_up"] = False
        triggers["funding_trending_down"] = False
        triggers["funding_sign_flip"] = False

    return triggers


def _compute_oi_triggers(oi_data: list[dict]) -> dict:
    triggers: dict = {}

    if not oi_data or not isinstance(oi_data, list) or len(oi_data) < 4:
        triggers["oi_change_pct"] = 0
        triggers["oi_building"] = False
        triggers["oi_building_strong"] = False
        triggers["oi_declining"] = False
        triggers["oi_declining_strong"] = False
        triggers["oi_acceleration"] = 0
        triggers["oi_values"] = []
        return triggers

    vals = [float(o["sumOpenInterestValue"]) for o in oi_data]
    triggers["oi_values"] = vals   # stash for divergence calc

    h = len(vals) // 2
    early = sum(vals[:h]) / h
    late = sum(vals[h:]) / (len(vals) - h)
    chg = pct(early, late)
    triggers["oi_change_pct"] = chg
    triggers["oi_building"] = chg > 5
    triggers["oi_building_strong"] = chg > 10
    triggers["oi_declining"] = chg < -5
    triggers["oi_declining_strong"] = chg < -10

    if len(vals) >= 8:
        recent = sum(vals[-6:]) / 6
        prior = sum(vals[-12:-6]) / 6 if len(vals) >= 12 else sum(vals[:6]) / 6
        triggers["oi_acceleration"] = pct(prior, recent)
    else:
        triggers["oi_acceleration"] = 0

    return triggers


def _compute_ls_triggers(ls_data: list[dict]) -> dict:
    triggers: dict = {}
    if not ls_data or not isinstance(ls_data, list) or len(ls_data) < 3:
        triggers["ls_ratio_avg"] = 1.0
        triggers["ls_ratio_last"] = 1.0
        for k in [
            "ls_long_heavy", "ls_short_heavy", "ls_extreme_long",
            "ls_extreme_short", "ls_trending_longer", "ls_trending_shorter",
        ]:
            triggers[k] = False
        return triggers

    vals = [float(r["longShortRatio"]) for r in ls_data]
    avg = sum(vals) / len(vals)
    triggers["ls_ratio_avg"] = avg
    triggers["ls_ratio_last"] = vals[-1]
    triggers["ls_long_heavy"] = avg > 1.5
    triggers["ls_short_heavy"] = avg < 0.7
    triggers["ls_extreme_long"] = avg > 2.0
    triggers["ls_extreme_short"] = avg < 0.5

    if len(vals) >= 4:
        h = len(vals) // 2
        e = sum(vals[:h]) / h
        l = sum(vals[h:]) / (len(vals) - h)
        triggers["ls_trending_longer"] = l > e * 1.1
        triggers["ls_trending_shorter"] = l < e * 0.9
    else:
        triggers["ls_trending_longer"] = False
        triggers["ls_trending_shorter"] = False

    return triggers


def _compute_taker_triggers(taker_data: list[dict]) -> dict:
    triggers: dict = {}
    if not taker_data or not isinstance(taker_data, list) or len(taker_data) < 3:
        triggers["taker_ratio_avg"] = 1.0
        for k in [
            "taker_buy_dominant", "taker_sell_dominant",
            "taker_strong_buy", "taker_strong_sell",
            "taker_imbalance_growing",
        ]:
            triggers[k] = False
        return triggers

    vals = [float(t["buySellRatio"]) for t in taker_data]
    avg = sum(vals) / len(vals)
    triggers["taker_ratio_avg"] = avg
    triggers["taker_buy_dominant"] = avg > 1.1
    triggers["taker_sell_dominant"] = avg < 0.9
    triggers["taker_strong_buy"] = avg > 1.3
    triggers["taker_strong_sell"] = avg < 0.7

    if len(vals) >= 4:
        h = len(vals) // 2
        e = sum(vals[:h]) / h
        l = sum(vals[h:]) / (len(vals) - h)
        triggers["taker_imbalance_growing"] = abs(l - 1.0) > abs(e - 1.0)
    else:
        triggers["taker_imbalance_growing"] = False

    return triggers


def _compute_spot_triggers(spot_candles: list[dict],
                           futures_candles_1h: list[dict]) -> dict:
    triggers: dict = {}
    if not spot_candles or len(spot_candles) < 6 or not futures_candles_1h:
        triggers["spot_fut_vol_ratio"] = 0
        triggers["spot_leading"] = False
        triggers["premium_avg"] = 0
        triggers["premium_trending_up"] = False
        triggers["premium_trending_down"] = False
        triggers["spot_taker_buy_pct"] = 50
        triggers["spot_accumulating"] = False
        triggers["spot_distributing"] = False
        return triggers

    # Use last 24 hourly bars for comparison
    spot_window = spot_candles[-24:]
    fut_window = futures_candles_1h[-24:]

    spot_vol = sum(c["quote_vol"] for c in spot_window)
    fut_vol = sum(c["quote_vol"] for c in fut_window)
    triggers["spot_fut_vol_ratio"] = spot_vol / fut_vol if fut_vol > 0 else 0
    triggers["spot_leading"] = triggers["spot_fut_vol_ratio"] > 0.5

    # Premium / discount
    premiums = []
    for sc in spot_window:
        for fc in fut_window:
            if abs(sc["ts"] - fc["ts"]) < 3600 * 1000:
                if sc["close"] > 0:
                    premiums.append(pct(sc["close"], fc["close"]))
                break
    triggers["premium_avg"] = sum(premiums) / len(premiums) if premiums else 0
    triggers["premium_trending_up"] = len(premiums) >= 4 and premiums[-1] > premiums[0]
    triggers["premium_trending_down"] = len(premiums) >= 4 and premiums[-1] < premiums[0]

    # Spot taker buy %
    tbp = [c["taker_buy_quote"] / c["quote_vol"] * 100
           for c in spot_window if c["quote_vol"] > 0]
    triggers["spot_taker_buy_pct"] = sum(tbp) / len(tbp) if tbp else 50
    triggers["spot_accumulating"] = triggers["spot_taker_buy_pct"] > 55
    triggers["spot_distributing"] = triggers["spot_taker_buy_pct"] < 45

    return triggers


# ---------------------------------------------------------------------------
# OI / Price Divergence  (compound trigger)
# ---------------------------------------------------------------------------

def _compute_oi_price_divergence(
    oi_values: list[float],
    candles_1h: list[dict],
    funding_triggers: dict,
    ls_triggers: dict,
) -> dict:
    """
    OI building while price stays flat = coiled spring.

    Windows: 12h, 24h, 48h  (mapped to 1h candles).
    """
    triggers: dict = {}

    for level_key in ["oi_price_div_moderate", "oi_price_div_strong",
                      "oi_price_div_extreme", "oi_div_squeeze_up",
                      "oi_div_squeeze_down"]:
        triggers[level_key] = False

    triggers["oi_div_score"] = 0.0
    triggers["oi_div_duration_hours"] = 0

    if len(oi_values) < 12 or len(candles_1h) < 12:
        return triggers

    divergence_detected = False

    for level, (hours, min_oi, max_price) in cfg.OI_DIV_WINDOWS.items():
        if len(oi_values) < hours or len(candles_1h) < hours:
            continue

        oi_slice = oi_values[-hours:]
        candle_slice = candles_1h[-hours:]

        oi_start = sum(oi_slice[:3]) / 3
        oi_end = sum(oi_slice[-3:]) / 3
        oi_change = pct(oi_start, oi_end)

        price_range = compute_price_range(candle_slice)

        if oi_change > min_oi and price_range < max_price:
            key = f"oi_price_div_{level}"
            triggers[key] = True
            divergence_detected = True

            div_score = oi_change / max(price_range, 0.1)
            if div_score > triggers["oi_div_score"]:
                triggers["oi_div_score"] = div_score

    # Duration: count consecutive hours of OI growth with tight price
    if divergence_detected and len(oi_values) >= 6 and len(candles_1h) >= 6:
        duration = 0
        for lookback in range(6, min(len(oi_values), len(candles_1h)) + 1):
            oi_sl = oi_values[-lookback:]
            c_sl = candles_1h[-lookback:]
            oi_s = sum(oi_sl[:3]) / 3
            oi_e = sum(oi_sl[-3:]) / 3
            if pct(oi_s, oi_e) > 5 and compute_price_range(c_sl) < 8:
                duration = lookback
            else:
                break
        triggers["oi_div_duration_hours"] = duration

    # Direction inference
    if divergence_detected:
        funding_pos = funding_triggers.get("funding_extreme_pos", False) or funding_triggers.get("funding_very_extreme_pos", False)
        funding_neg = funding_triggers.get("funding_extreme_neg", False) or funding_triggers.get("funding_very_extreme_neg", False)
        ls_long = ls_triggers.get("ls_long_heavy", False) or ls_triggers.get("ls_extreme_long", False)
        ls_short = ls_triggers.get("ls_short_heavy", False) or ls_triggers.get("ls_extreme_short", False)

        if funding_pos or ls_long:
            triggers["oi_div_squeeze_down"] = True  # long squeeze likely -> DOWN
        if funding_neg or ls_short:
            triggers["oi_div_squeeze_up"] = True    # short squeeze likely -> UP

    return triggers


# ---------------------------------------------------------------------------
# Compound direction signals
# ---------------------------------------------------------------------------

def _compute_compound_direction_triggers(triggers: dict) -> dict:
    """
    Compound signals that combine multiple indicators for directional conviction.

    These are the key direction predictors:
    - Long squeeze (DOWN): funding positive + longs stacked + OI building
    - Short squeeze (UP): funding negative + shorts stacked + OI building
    - Spot accumulation (UP): spot taker buying + spot leading + volume building
    - Spot distribution (DOWN): spot taker selling + spot leading + volume building
    """
    ct: dict = {}

    # --- Funding direction (positive = longs pay shorts, negative = shorts pay longs)
    funding_positive = (
        triggers.get("funding_extreme_pos", False)
        or triggers.get("funding_very_extreme_pos", False)
        or triggers.get("funding_trending_up", False)
    )
    funding_negative = (
        triggers.get("funding_extreme_neg", False)
        or triggers.get("funding_very_extreme_neg", False)
        or triggers.get("funding_trending_down", False)
    )

    # --- L/S positioning
    ls_long_heavy = (
        triggers.get("ls_long_heavy", False)
        or triggers.get("ls_extreme_long", False)
    )
    ls_short_heavy = (
        triggers.get("ls_short_heavy", False)
        or triggers.get("ls_extreme_short", False)
    )

    # --- OI building
    oi_building = (
        triggers.get("oi_building", False)
        or triggers.get("oi_building_strong", False)
    )

    # Long squeeze setup: longs are stacked, they'll get liquidated downward
    # Fires if L/S is long heavy AND at least one of (funding positive, OI building)
    long_squeeze_count = sum([funding_positive, ls_long_heavy, oi_building])
    ct["long_squeeze_setup"] = long_squeeze_count >= 2 and ls_long_heavy

    # Short squeeze setup: shorts are stacked, they'll get squeezed upward
    # Fires if L/S is short heavy AND at least one of (funding negative, OI building)
    short_squeeze_count = sum([funding_negative, ls_short_heavy, oi_building])
    ct["short_squeeze_setup"] = short_squeeze_count >= 2 and ls_short_heavy

    # --- Spot conviction signals
    spot_accumulating = triggers.get("spot_accumulating", False)
    spot_distributing = triggers.get("spot_distributing", False)
    spot_leading = triggers.get("spot_leading", False)
    vol_building = triggers.get("vol_building", False)

    # Spot accumulation: real buying on spot = UP
    # Requires spot_accumulating AND at least one of (spot_leading, vol_building)
    ct["spot_accumulation"] = (
        spot_accumulating
        and (spot_leading or vol_building)
    )

    # Spot distribution: real selling on spot = DOWN
    # Requires spot_distributing AND at least one of (spot_leading, vol_building)
    ct["spot_distribution"] = (
        spot_distributing
        and (spot_leading or vol_building)
    )

    # --- Taker pressure compound signals ---
    # Combines futures taker dominance with imbalance growing for strong direction
    taker_buy = (
        triggers.get("taker_strong_buy", False)
        or triggers.get("taker_buy_dominant", False)
    )
    taker_sell = (
        triggers.get("taker_strong_sell", False)
        or triggers.get("taker_sell_dominant", False)
    )
    taker_growing = triggers.get("taker_imbalance_growing", False)

    # --- Kline taker flow direction ---
    # The taker_buy_pct_avg from kline data directly measures aggressive buy/sell
    kline_tbp = triggers.get("taker_buy_pct_avg", 50)
    ct["kline_taker_buying"] = kline_tbp > 52   # net buying from kline data
    ct["kline_taker_selling"] = kline_tbp < 48  # net selling from kline data

    # Taker pressure UP: buyers dominating AND imbalance growing
    ct["taker_pressure_up"] = taker_buy and taker_growing

    # Taker pressure DOWN: sellers dominating AND imbalance growing
    ct["taker_pressure_down"] = taker_sell and taker_growing

    # Flush-reversal guard: suppress DOWN when (rsi<25 OR 1.5h drop >12%) AND latest bar has long lower wick.
    ct["flush_reversal_guard"] = (
        (triggers.get("rsi_15m_oversold", False) or triggers.get("capitulation_drop", False))
        and triggers.get("long_lower_wick", False)
    )

    # Bullish OI confluence: oi_building_strong + taker buy dominance + kline taker buying (proxy for price above vwap/accumulation)
    oi_rising_strong = triggers.get("oi_building_strong", False)
    taker_buy_dominant = (
        triggers.get("taker_strong_buy", False)
        or triggers.get("taker_buy_dominant", False)
    )
    kline_buying = triggers.get("taker_buy_pct_avg", 50) > 52
    ct["bullish_oi_confluence"] = oi_rising_strong and taker_buy_dominant and kline_buying

    return ct


# ---------------------------------------------------------------------------
# Master: compute all triggers + scores for a symbol
# ---------------------------------------------------------------------------

def compute_all_triggers(data: dict) -> dict | None:
    """
    Given a data dict from data.fetch_symbol_data, compute every trigger flag
    and the composite UP_SCORE / DOWN_SCORE.

    Returns dict with keys: triggers, up_score, down_score, signal_level,
    direction_bias, active_triggers_up, active_triggers_down.
    """
    klines_15m = data.get("klines_15m", [])
    klines_1h = data.get("klines_1h", [])

    if len(klines_1h) < 20:
        return None

    # Build trigger dict from all sources (kline triggers now run on 1h for
    # smoother inputs; 15m buffer still fetched for any helpers that need it).
    t = _compute_kline_triggers(klines_1h)

    t.update(_compute_funding_triggers(data.get("funding", [])))
    oi_t = _compute_oi_triggers(data.get("oi_hist", []))
    t.update(oi_t)
    ls_t = _compute_ls_triggers(data.get("ls_ratio", []))
    t.update(ls_t)
    t.update(_compute_taker_triggers(data.get("taker_ratio", [])))
    t.update(_compute_spot_triggers(data.get("spot_1h", []), klines_1h))

    # OI/Price divergence
    oi_vals = oi_t.get("oi_values", [])
    div_t = _compute_oi_price_divergence(oi_vals, klines_1h,
                                         {k: t[k] for k in t if k.startswith("funding_")},
                                         ls_t)
    t.update(div_t)

    # Compound direction signals
    compound_t = _compute_compound_direction_triggers(t)
    t.update(compound_t)

    # 4h trend gate on long_squeeze_setup: a confirmed uptrend flips the squeeze
    # read (rising OI + long-heavy LS is trend continuation, not a coiled bomb).
    klines_4h = data.get("klines_4h", []) or []
    t["long_squeeze_suppressed_uptrend"] = False
    if t.get("long_squeeze_setup", False) and len(klines_4h) >= 12:
        closes_4h = [c["close"] for c in klines_4h]
        period = 12
        k = 2.0 / (period + 1)
        ema = sum(closes_4h[:period]) / period
        ema_series = [ema]
        for price in closes_4h[period:]:
            ema = price * k + ema * (1 - k)
            ema_series.append(ema)
        current_close = closes_4h[-1]
        ema_last = ema_series[-1]
        slope_ok = len(ema_series) >= 3 and (ema_series[-1] - ema_series[-3]) > 0
        if current_close > ema_last and slope_ok:
            t["long_squeeze_setup"] = False
            t["long_squeeze_suppressed_uptrend"] = True

    # --- Score computation (mutually exclusive groups) ---
    # Within each group, only the FIRST (highest priority) matching trigger scores.
    # This prevents double-counting overlapping conditions.
    up_score = 0.0
    down_score = 0.0
    active_up = []
    active_down = []
    # Direction delta: net directional contribution (positive = UP, negative = DOWN)
    # Only counts the DIFFERENCE between UP and DOWN weights per trigger,
    # so symmetric triggers (equal UP/DOWN) contribute zero to direction.
    direction_delta = 0.0

    for group_name, entries in cfg.TRIGGER_GROUPS.items():
        for key, w_up, w_dn in entries:
            if t.get(key, False):
                if w_up > 0:
                    up_score += w_up
                    active_up.append((key, w_up))
                if w_dn > 0:
                    down_score += w_dn
                    active_down.append((key, w_dn))
                direction_delta += (w_up - w_dn)
                break  # only first match per group

    # Flush-reversal guard: halve DOWN when a capitulation pattern is detected
    if t.get("flush_reversal_guard", False):
        down_score *= 0.5

    # Determine signal level
    max_score = max(up_score, down_score)
    if max_score >= cfg.SCORE_FIRE:
        level = "FIRE"
    elif max_score >= cfg.SCORE_READY:
        level = "READY"
    elif max_score >= cfg.SCORE_SETUP:
        level = "SETUP"
    else:
        level = None

    # Direction bias based on direction_delta (net of asymmetric contributions)
    # Use threshold of 1.0 to filter noise but keep directional calls
    if direction_delta > 1.0:
        bias = "UP"
    elif direction_delta < -1.0:
        bias = "DOWN"
    else:
        bias = "NEUTRAL"

    # Sort active triggers by weight descending
    active_up.sort(key=lambda x: -x[1])
    active_down.sort(key=lambda x: -x[1])

    return {
        "triggers": t,
        "up_score": round(up_score, 2),
        "down_score": round(down_score, 2),
        "max_score": round(max_score, 2),
        "signal_level": level,
        "direction_bias": bias,
        "active_triggers_up": active_up,
        "active_triggers_down": active_down,
    }
