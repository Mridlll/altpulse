"""
Main 15-minute signal scanner service.

Runs continuously, scanning all Binance USDT-M perpetual futures every
15 minutes (aligned to candle closes), scoring each coin against trigger
heuristics, and outputting actionable signals.
"""

import asyncio
import sys
import io
import time
import logging
import logging.handlers
import os
from datetime import datetime, timezone

import aiohttp

from . import config as cfg
from . import data as datafetch
from . import triggers as trig
from . import db
from . import notify

# ---------------------------------------------------------------------------
# Windows console encoding fix
# ---------------------------------------------------------------------------
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------

def _setup_logging():
    os.makedirs(cfg.LOG_DIR, exist_ok=True)

    root = logging.getLogger("altpulse")
    root.setLevel(getattr(logging, cfg.LOG_LEVEL, logging.INFO))

    fmt = logging.Formatter(
        "[%(asctime)s] %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # File handler (rotating)
    fh = logging.handlers.RotatingFileHandler(
        cfg.LOG_FILE, maxBytes=cfg.LOG_MAX_BYTES,
        backupCount=cfg.LOG_BACKUP_COUNT, encoding="utf-8",
    )
    fh.setFormatter(fmt)
    root.addHandler(fh)

    # Console handler
    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    root.addHandler(ch)

    return root


log = _setup_logging()

# ---------------------------------------------------------------------------
# Supplementary data cache
# ---------------------------------------------------------------------------

_supp_cache: dict[str, dict] = {}      # symbol -> supplementary data
_supp_cache_ts: float = 0.0            # epoch when cache was last populated
_last_scan_results: list[dict] = []    # results from last full scan (for RVOL)
_rvol_alerted: dict[str, float] = {}   # symbol -> timestamp of last RVOL alert


def _is_cache_stale() -> bool:
    return (time.time() - _supp_cache_ts) > cfg.SUPPLEMENTARY_CACHE_TTL


# ---------------------------------------------------------------------------
# Display helpers (ASCII safe)
# ---------------------------------------------------------------------------

def _sep(char: str = "-", width: int = 100) -> str:
    return char * width


def _print_header(title: str, width: int = 100):
    print(_sep("=", width))
    print(f"  {title}")
    print(_sep("=", width))


def _signal_label(level: str | None) -> str:
    if level == "FIRE":
        return "[FIRE]  "
    if level == "READY":
        return "[READY] "
    if level == "SETUP":
        return "[SETUP] "
    return "        "


# ---------------------------------------------------------------------------
# Single scan cycle
# ---------------------------------------------------------------------------

async def run_scan_cycle(session: aiohttp.ClientSession,
                         symbols: list[str],
                         cycle_num: int) -> list[dict]:
    """
    Execute one full scan cycle.

    Returns list of signal dicts for coins that crossed SETUP or above.
    """
    global _supp_cache, _supp_cache_ts

    scan_start = time.time()
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    print()
    _print_header(f"SCAN CYCLE #{cycle_num}  --  {now_utc}")

    need_supp = _is_cache_stale() or cycle_num == 1
    fetch_mode = "FULL (klines + supplementary)" if need_supp else "FAST (klines only)"
    print(f"  Symbols: {len(symbols)}  |  Fetch mode: {fetch_mode}")
    print()

    # -- Fetch data --
    def progress(done, total):
        sys.stdout.write(f"\r  Fetching data... {done}/{total} symbols")
        sys.stdout.flush()

    all_data = await datafetch.fetch_all_symbols_data(
        session, symbols,
        include_supplementary=need_supp,
        progress_cb=progress,
    )
    print(f"\r  Fetching data... {len(all_data)}/{len(symbols)} symbols  [done]")

    # Merge supplementary cache when doing a fast fetch
    if need_supp:
        # Save supplementary data to cache
        for sym, d in all_data.items():
            _supp_cache[sym] = {
                k: d[k] for k in ["klines_4h", "spot_1h", "funding",
                                   "oi_hist", "ls_ratio", "taker_ratio"]
                if k in d
            }
        _supp_cache_ts = time.time()
    else:
        # Merge cached supplementary into fresh kline data
        for sym, d in all_data.items():
            if sym in _supp_cache:
                for k, v in _supp_cache[sym].items():
                    if k not in d or not d[k]:
                        d[k] = v

    # -- Compute triggers for every symbol --
    results: list[dict] = []
    for sym, d in all_data.items():
        try:
            res = trig.compute_all_triggers(d)
            if res is not None:
                res["symbol"] = sym
                results.append(res)
        except Exception as exc:
            log.debug("Trigger computation failed for %s: %s", sym, exc)

    if not results:
        print("  No results computed.")
        return []

    # Sort by max_score descending
    results.sort(key=lambda r: r["max_score"], reverse=True)

    # -- Dashboard output --
    _print_dashboard(results, cycle_num)

    # -- Persist new signals to DB --
    new_signals = await _persist_signals(results)

    elapsed = time.time() - scan_start
    print(f"\n  Scan completed in {elapsed:.1f}s  |  {len(results)} symbols scored  |  {len(new_signals)} new signals")
    print(_sep("="))

    # Cache results for RVOL fast loop
    global _last_scan_results
    _last_scan_results = results

    # -- Send notifications --
    if notify.is_configured():
        try:
            await notify.send_signal_alerts(session, new_signals)
            await notify.send_scan_summary(
                session,
                all_results=results,
                new_signals=new_signals,
                elapsed=elapsed,
                total_symbols=len(symbols),
            )
        except Exception as exc:
            log.warning("Notification error (non-fatal): %s", exc)

    return new_signals


def _print_dashboard(results: list[dict], cycle_num: int):
    """Print clean ASCII dashboard."""

    # --- Top 20 by score ---
    print()
    print(f"  TOP 20 COINS BY SCORE")
    print(f"  {'RANK':<5} {'SYMBOL':<14} {'DIR':<6} {'UP':>7} {'DOWN':>7} {'MAX':>7} {'LEVEL':<10} TOP TRIGGERS")
    print(f"  {'-'*5} {'-'*14} {'-'*6} {'-'*7} {'-'*7} {'-'*7} {'-'*10} {'-'*40}")

    for i, r in enumerate(results[:20], 1):
        sym = r["symbol"]
        bias = r["direction_bias"]
        up = r["up_score"]
        dn = r["down_score"]
        mx = r["max_score"]
        lvl = r.get("signal_level") or ""
        label = _signal_label(r.get("signal_level"))

        # Top 3 triggers for the dominant direction
        if bias == "UP":
            top_trigs = r["active_triggers_up"][:3]
        else:
            top_trigs = r["active_triggers_down"][:3]
        trig_str = ", ".join(f"{k}({w:.1f})" for k, w in top_trigs)

        print(f"  {i:<5} {sym:<14} {bias:<6} {up:>7.1f} {dn:>7.1f} {mx:>7.1f} {label}  {trig_str}")

        # Detail line for top 5
        if i <= 5:
            t = r["triggers"]
            funding_pct = t.get("funding_avg", 0) * 100
            oi_chg = t.get("oi_change_pct", 0)
            ls = t.get("ls_ratio_avg", 1)
            taker = t.get("taker_ratio_avg", 1)
            vol_chg = t.get("vol_change_pct", 0)
            bb = t.get("bb_width_latest", 0)
            rng = t.get("price_range_12h_pct", 0)
            div_score = t.get("oi_div_score", 0)
            print(f"         Fund:{funding_pct:+.4f}% OI:{oi_chg:+.1f}% L/S:{ls:.2f} "
                  f"Taker:{taker:.2f} Vol:{vol_chg:+.0f}% BB:{bb:.2f}% "
                  f"Rng12h:{rng:.2f}% Div:{div_score:.1f}")

    # --- OI/Price Divergence Watchlist ---
    div_coins = [r for r in results
                 if r["triggers"].get("oi_price_div_moderate")
                 or r["triggers"].get("oi_price_div_strong")
                 or r["triggers"].get("oi_price_div_extreme")]

    if div_coins:
        print()
        print(f"  OI/PRICE DIVERGENCE WATCHLIST ({len(div_coins)} coins)")
        print(f"  {'SYMBOL':<14} {'OI Chg%':>8} {'Range%':>8} {'DivScore':>9} {'Duration':>9} {'Squeeze':>10}")
        print(f"  {'-'*14} {'-'*8} {'-'*8} {'-'*9} {'-'*9} {'-'*10}")

        div_coins.sort(key=lambda r: r["triggers"].get("oi_div_score", 0), reverse=True)
        for r in div_coins[:15]:
            t = r["triggers"]
            oi_chg = t.get("oi_change_pct", 0)
            rng = t.get("price_range_24h_pct", 0)
            ds = t.get("oi_div_score", 0)
            dur = t.get("oi_div_duration_hours", 0)
            sq = "UP" if t.get("oi_div_squeeze_up") else ("DOWN" if t.get("oi_div_squeeze_down") else "-")
            print(f"  {r['symbol']:<14} {oi_chg:>+8.1f} {rng:>8.2f} {ds:>9.1f} {dur:>7}h   {sq:>8}")

    # --- Signals by level ---
    for level in ["FIRE", "READY", "SETUP"]:
        level_coins = [r for r in results if r.get("signal_level") == level]
        if level_coins:
            print()
            print(f"  {level} SIGNALS ({len(level_coins)} coins)")
            print(f"  {'SYMBOL':<14} {'DIR':<6} {'SCORE':>7} {'PRICE':>14}")
            print(f"  {'-'*14} {'-'*6} {'-'*7} {'-'*14}")
            for r in level_coins[:15]:
                price = r["triggers"].get("last_close", 0)
                print(f"  {r['symbol']:<14} {r['direction_bias']:<6} "
                      f"{r['max_score']:>7.1f} {price:>14.6g}")


async def _persist_signals(results: list[dict]) -> list[dict]:
    """Save new SETUP+ signals to DB, deduplicating against recent signals."""
    new_signals = []

    for r in results:
        level = r.get("signal_level")
        if level is None:
            continue

        sym = r["symbol"]
        bias = r["direction_bias"]

        if await db.was_recently_signaled(sym, bias, minutes=cfg.NOTIFY_COOLDOWN_MINUTES):
            continue

        price = r["triggers"].get("last_close", 0)
        score = r["max_score"]

        sig_id = await db.insert_signal(
            symbol=sym,
            direction=bias,
            score=score,
            level=level,
            triggers=r["triggers"],
            price=price,
            up_score=r["up_score"],
            down_score=r["down_score"],
        )
        r["signal_id"] = sig_id
        new_signals.append(r)
        log.info("NEW SIGNAL: %s %s %s score=%.1f price=%.6g",
                 level, sym, bias, score, price)

    return new_signals


# ---------------------------------------------------------------------------
# RVOL fast loop - checks FIRE/READY coins for volume spikes
# ---------------------------------------------------------------------------

async def _check_rvol(session: aiohttp.ClientSession, symbol: str) -> dict | None:
    """Check if a symbol has a RVOL spike right now."""
    # Fetch last 12 5m candles (1h of data)
    raw = await datafetch._fetch_json(
        session, f"{cfg.BINANCE_FAPI}/fapi/v1/klines",
        {"symbol": symbol, "interval": "5m", "limit": 12},
    )
    if not raw or len(raw) < 6:
        return None

    vols = [float(k[7]) for k in raw]  # quote volume
    closes = [float(k[4]) for k in raw]

    # RVOL = latest bar volume / average of prior bars
    avg_vol = sum(vols[:-1]) / len(vols[:-1])
    latest_vol = vols[-1]
    rvol = latest_vol / avg_vol if avg_vol > 0 else 0

    # 5m price change
    if len(closes) >= 2 and closes[-2] > 0:
        pct_change = ((closes[-1] - closes[-2]) / closes[-2]) * 100
    else:
        pct_change = 0

    if rvol >= cfg.RVOL_THRESHOLD and abs(pct_change) >= cfg.RVOL_MIN_PRICE_CHANGE:
        return {
            "rvol": rvol,
            "price": closes[-1],
            "pct_change_5m": pct_change,
            "direction": "UP" if pct_change > 0 else "DOWN",
        }
    return None


async def _rvol_loop(session: aiohttp.ClientSession, total_wait: float):
    """Run RVOL checks every 90s on FIRE/READY coins until next full scan."""
    global _rvol_alerted

    # Get FIRE and READY coins from last scan
    watchlist = [r for r in _last_scan_results
                 if r.get("signal_level") in ("FIRE", "READY")]
    if not watchlist:
        await asyncio.sleep(total_wait)
        return

    watch_syms = [(r["symbol"], r["max_score"], r.get("signal_level", ""),
                   r["direction_bias"]) for r in watchlist]

    elapsed = 0
    while elapsed < total_wait:
        await asyncio.sleep(min(cfg.RVOL_INTERVAL_SECONDS, total_wait - elapsed))
        elapsed += cfg.RVOL_INTERVAL_SECONDS

        if elapsed >= total_wait:
            break

        now = time.time()
        checked = 0
        for sym, score, level, bias in watch_syms:
            # Skip if already alerted in last 15 min
            if sym in _rvol_alerted and (now - _rvol_alerted[sym]) < 900:
                continue

            result = await _check_rvol(session, sym)
            if result:
                _rvol_alerted[sym] = now
                log.info("RVOL SPIKE: %s %s rvol=%.1fx 5m=%+.2f%% [%s score=%.1f]",
                         sym, result["direction"], result["rvol"],
                         result["pct_change_5m"], level, score)
                try:
                    await notify.send_rvol_alert(
                        session, sym, result["price"], result["rvol"],
                        result["pct_change_5m"], result["direction"],
                        score, level,
                    )
                except Exception as exc:
                    log.warning("RVOL notification error: %s", exc)
                checked += 1

            await asyncio.sleep(0.2)  # rate limit friendly

        if checked:
            print(f"  RVOL check: {checked} spike(s) detected in {len(watch_syms)} watched coins")

    # Clean old alerts
    cutoff = time.time() - 3600
    _rvol_alerted = {k: v for k, v in _rvol_alerted.items() if v > cutoff}


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

async def run_forever():
    """Entry point: run the scanner in a continuous 15-minute loop."""

    _print_header("15-MINUTE SIGNAL SCANNER  --  Binance USDT-M Perps")
    print(f"  Scan interval: {cfg.SCAN_INTERVAL_SECONDS}s")
    print(f"  Score thresholds: SETUP>{cfg.SCORE_SETUP}  READY>{cfg.SCORE_READY}  FIRE>{cfg.SCORE_FIRE}")
    print(f"  Database: {cfg.SQLITE_PATH}")
    print(f"  Log file: {cfg.LOG_FILE}")
    print(_sep("="))

    await db.init_db()

    connector = aiohttp.TCPConnector(limit=50, ttl_dns_cache=300)
    async with aiohttp.ClientSession(connector=connector) as session:

        # Fetch symbol list and filter by OI
        all_symbols = await datafetch.get_all_futures_symbols(session)
        if not all_symbols:
            log.error("Failed to fetch symbol list. Exiting.")
            return
        log.info("Found %d USDT-M perpetual symbols", len(all_symbols))

        symbols = await datafetch.filter_by_oi(session, all_symbols, cfg.MIN_OI_USD)
        if not symbols:
            log.error("No symbols passed OI filter. Exiting.")
            return

        cycle = 0
        while True:
            cycle += 1

            # Refresh symbol list + OI filter every 10 cycles
            if cycle % 10 == 1 and cycle > 1:
                refreshed = await datafetch.get_all_futures_symbols(session)
                if refreshed:
                    refreshed = await datafetch.filter_by_oi(session, refreshed, cfg.MIN_OI_USD)
                    if refreshed:
                        symbols = refreshed

            try:
                await run_scan_cycle(session, symbols, cycle)
            except Exception as exc:
                log.exception("Scan cycle %d failed: %s", cycle, exc)

            # Wait until next 15-minute boundary
            now = datetime.now(timezone.utc)
            minutes_past = now.minute % 15
            seconds_past = minutes_past * 60 + now.second
            wait = cfg.SCAN_INTERVAL_SECONDS - seconds_past + 30  # 30s after candle close
            if wait <= 0:
                wait = cfg.SCAN_INTERVAL_SECONDS
            if wait > cfg.SCAN_INTERVAL_SECONDS:
                wait = cfg.SCAN_INTERVAL_SECONDS

            next_run = now.timestamp() + wait
            next_str = datetime.fromtimestamp(next_run, tz=timezone.utc).strftime("%H:%M:%S UTC")
            print(f"\n  Next scan at {next_str} (waiting {wait}s)...")

            # RVOL fast loop: check flagged coins every 90s between full scans
            if cfg.RVOL_ENABLED and _last_scan_results:
                await _rvol_loop(session, wait)
            else:
                await asyncio.sleep(wait)


async def run_once():
    """Run a single scan cycle and exit. Used for testing."""
    await db.init_db()

    connector = aiohttp.TCPConnector(limit=50, ttl_dns_cache=300)
    async with aiohttp.ClientSession(connector=connector) as session:
        all_symbols = await datafetch.get_all_futures_symbols(session)
        if not all_symbols:
            log.error("Failed to fetch symbol list.")
            return

        symbols = await datafetch.filter_by_oi(session, all_symbols, cfg.MIN_OI_USD)
        log.info("Scanning %d symbols (>=$%sM OI)", len(symbols), f"{cfg.MIN_OI_USD/1e6:.0f}")
        await run_scan_cycle(session, symbols, 1)

    await db.close_db()
