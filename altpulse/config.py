"""
Configuration for the 15-minute signal scanner.
All tunable parameters live here.
"""

import os

# ---------------------------------------------------------------------------
# Scan settings
# ---------------------------------------------------------------------------
SCAN_INTERVAL_SECONDS = 15 * 60          # 15 minutes
FIRST_RUN_FULL_FETCH = True              # first run fetches everything

# Minimum OI in USD to consider a coin (filters illiquid junk)
MIN_OI_USD = 2_000_000

# Symbols to exclude from the scan universe. Majors and metals don't move
# enough to be useful for impulsive-alt signal hunting. Extend as needed.
EXCLUDED_SYMBOLS = {
    "BTCUSDT", "ETHUSDT", "SOLUSDT",   # majors
    "PAXGUSDT",                         # tokenized gold
}

# ---------------------------------------------------------------------------
# Binance API endpoints
# ---------------------------------------------------------------------------
BINANCE_FAPI = "https://fapi.binance.com"
BINANCE_SPOT = "https://api.binance.com"

# Rate-limit / batching
BATCH_SIZE = 30                          # symbols per concurrent batch
BATCH_DELAY = 0.4                        # seconds between batches
REQUEST_TIMEOUT = 15                     # seconds per HTTP request
MAX_RETRIES = 2

# ---------------------------------------------------------------------------
# Trigger weights  (from 10-day frequency analysis + new compound signal)
# ---------------------------------------------------------------------------
# Each weight is applied when the condition is True.
# Separate UP / DOWN weights where the trigger is directional.

# Triggers are organized into MUTUALLY EXCLUSIVE tiers within each category.
# The scoring engine picks the HIGHEST matching tier, not all of them.
# This prevents double-counting (e.g., extreme_long implying long_heavy).

TRIGGER_GROUPS = {
    # Each group: list of (key, UP_weight, DOWN_weight) in priority order (highest first).
    # Only the first matching trigger in each group scores.

    "volume_trend": [
        ("vol_building",     3.0, 3.0),
        ("vol_compressing",  2.0, 2.5),
        ("vol_declining",    1.5, 2.0),
    ],
    "volatility_atr": [
        ("atr_compressing",  2.0, 2.0),
    ],
    "volatility_bb": [
        ("bb_narrowing",     2.0, 2.0),
    ],
    "consolidation": [
        ("was_consolidating", 2.0, 2.0),
    ],
    "funding_level": [
        # Extreme funding = magnitude signal + mild directional (squeeze thesis)
        ("funding_very_extreme_pos", 1.0, 3.5),
        # fires BIO/BASED pre-peak, 0% BTC/SOL — clean small-alt short-squeeze UP lever
        ("funding_very_extreme_neg", 5.0, 1.0),
        ("funding_extreme_pos",      1.0, 2.5),
        ("funding_extreme_neg",      2.5, 1.0),
    ],
    "funding_trend": [
        ("funding_sign_flip",     1.5, 1.5),
        ("funding_trending_up",   0.5, 1.5),
        ("funding_trending_down", 1.5, 0.5),
    ],
    "oi_level": [
        # Pick one: strong > moderate
        # oi_building_strong fires BIO/BASED/FOLKS/ORDI pre-peak, 0% BTC/SOL/ZAMA
        ("oi_building_strong",  8.5, 4.0),
        ("oi_declining_strong", 1.5, 4.5),
        ("oi_building",         4.5, 3.0),
        ("oi_declining",        1.5, 3.0),
    ],
    "ls_level": [
        # Pick one: extreme > heavy
        # Momentum thesis: top traders with heavy longs = UP, heavy shorts = DOWN
        ("ls_extreme_long",  4.0, 1.0),
        ("ls_extreme_short", 1.0, 4.0),
        ("ls_long_heavy",    3.0, 1.5),
        ("ls_short_heavy",   1.5, 3.0),
    ],
    "ls_trend": [
        # ls_trending_longer fires BIO/FOLKS/ORDI pre-peak, 0% BTC/SOL — clean small-alt UP lever
        ("ls_trending_longer",  3.5, 2.0),
        ("ls_trending_shorter", 2.0, 1.0),
    ],
    "taker_level": [
        # Pick one: strong > dominant
        ("taker_strong_buy",  7.5, 0.5),
        ("taker_strong_sell", 0.5, 5.0),
        ("taker_buy_dominant",  5.0, 1.0),
        ("taker_sell_dominant", 1.0, 3.5),
    ],
    "taker_trend": [
        ("taker_imbalance_growing", 2.0, 2.0),
        ("taker_buy_imbalance",     1.5, 1.5),
    ],
    "spot_volume": [
        ("spot_leading", 2.0, 2.0),
    ],
    "spot_flow": [
        ("spot_accumulating", 3.0, 0.5),
        ("spot_distributing", 0.5, 3.0),
    ],
    "premium": [
        ("premium_trending_up",   1.5, 0.5),
        ("premium_trending_down", 0.5, 1.5),
    ],
    "oi_div_level": [
        # Pick highest divergence level
        ("oi_price_div_extreme",  8.0, 8.0),
        ("oi_price_div_strong",   6.0, 6.0),
        ("oi_price_div_moderate", 4.5, 4.5),
    ],
    "oi_div_direction": [
        ("oi_div_squeeze_up",   7.0, 0.0),
        ("oi_div_squeeze_down", 0.0, 7.0),
    ],
    # --- Compound direction signals ---
    # These combine multiple indicators for strong directional conviction.
    # They don't conflict with individual triggers since they use separate keys.
    "squeeze_setup": [
        ("long_squeeze_setup",  0.0, 8.0),
        ("short_squeeze_setup", 8.0, 0.0),
    ],
    "spot_conviction": [
        ("spot_accumulation",  6.0, 0.0),
        ("spot_distribution",  0.0, 6.0),
    ],
    "taker_pressure": [
        ("taker_pressure_up",   5.0, 0.0),
        ("taker_pressure_down", 0.0, 5.0),
    ],
    "kline_taker_flow": [
        ("kline_taker_buying",  5.0, 0.0),
        ("kline_taker_selling", 0.0, 3.5),
    ],
    "bullish_confluence": [
        ("bullish_oi_confluence", 2.0, 0.0),
    ],
}

# Flat dict kept for backward compat with current_state scanner display
TRIGGER_WEIGHTS = {}
for _group, _entries in TRIGGER_GROUPS.items():
    for _key, _up, _dn in _entries:
        TRIGGER_WEIGHTS[_key] = {"UP": _up, "DOWN": _dn}

# ---------------------------------------------------------------------------
# Score thresholds
# ---------------------------------------------------------------------------
# Signal levels - actionability-based (lowered for better catch rate)
SCORE_SETUP = 16    # 3+ triggers, conditions building -> watchlist
SCORE_READY = 22    # 5+ triggers, strong confluence -> actively look for entry
SCORE_FIRE  = 30    # Strong confluence + directional conviction -> consider entering

# ---------------------------------------------------------------------------
# OI / Price Divergence thresholds
# ---------------------------------------------------------------------------
OI_DIV_WINDOWS = {
    # (hours, min_oi_change%, max_price_range%)
    "moderate": (12, 10.0, 3.0),
    "strong":   (24, 15.0, 5.0),
    "extreme":  (48, 20.0, 8.0),
}

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SQLITE_PATH = os.path.join(BASE_DIR, "signals.db")
LOG_DIR = os.path.join(BASE_DIR, "logs")
LOG_FILE = os.path.join(LOG_DIR, "scanner.log")

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
LOG_LEVEL = "INFO"
LOG_MAX_BYTES = 10 * 1024 * 1024   # 10 MB
LOG_BACKUP_COUNT = 5

# ---------------------------------------------------------------------------
# Cache TTLs (seconds) -- supplementary data refreshes hourly
# ---------------------------------------------------------------------------
SUPPLEMENTARY_CACHE_TTL = 3600      # 1 hour

# ---------------------------------------------------------------------------
# Notification settings
# ---------------------------------------------------------------------------
NOTIFY_FIRE          = True   # always notify FIRE signals
NOTIFY_READY         = True   # READY pings Discord; cooldown gates spam
NOTIFY_SETUP         = False  # SETUP is watchlist tier, too noisy to push

# Per (symbol, direction) cooldown for notifications. 4h prevents the same
# coin re-firing more than 6×/day in a single direction.
NOTIFY_COOLDOWN_MINUTES = 240
NOTIFY_OI_DIVERGENCE = True   # notify on OI/Price divergence watchlist entries
NOTIFY_SCAN_SUMMARY  = True   # send brief summary each cycle with READY+ signals

# Discord webhook
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")

# RVOL fast loop - checks FIRE/READY coins every 90s for volume spikes
RVOL_ENABLED = True
RVOL_INTERVAL_SECONDS = 90
RVOL_THRESHOLD = 10.0         # volume must be 10x the hourly average
RVOL_MIN_PRICE_CHANGE = 1.0   # minimum 1% 5m price change to trigger
