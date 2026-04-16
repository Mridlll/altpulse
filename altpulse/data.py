"""
Async data fetching layer for Binance USDT-M Futures and Spot.

Handles:
  - Futures klines (15m, 1h, 4h)
  - Spot klines (15m, 1h)
  - Funding rate history
  - Open Interest history
  - Long/Short account ratio
  - Taker buy/sell ratio
  - Rate limit management, retry with backoff, connection pooling
"""

import asyncio
import time
import logging
from datetime import datetime, timezone

import aiohttp

from . import config as cfg

log = logging.getLogger("altpulse.data")

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

async def _fetch_json(session: aiohttp.ClientSession, url: str,
                      params: dict | None = None,
                      retries: int = cfg.MAX_RETRIES) -> list | dict | None:
    """GET *url* with automatic retry / back-off on 429 and transient errors."""
    for attempt in range(retries + 1):
        try:
            async with session.get(
                url, params=params,
                timeout=aiohttp.ClientTimeout(total=cfg.REQUEST_TIMEOUT),
            ) as resp:
                if resp.status == 429:
                    wait = 2 * (attempt + 1)
                    log.warning("429 rate-limited on %s, waiting %ds", url, wait)
                    await asyncio.sleep(wait)
                    continue
                if resp.status == 418:
                    # IP ban -- long wait
                    log.error("418 IP ban on %s, waiting 60s", url)
                    await asyncio.sleep(60)
                    continue
                if resp.status != 200:
                    log.debug("HTTP %d on %s", resp.status, url)
                    return None
                return await resp.json()
        except asyncio.TimeoutError:
            log.debug("Timeout on %s (attempt %d)", url, attempt + 1)
        except Exception as exc:
            log.debug("Fetch error on %s: %s (attempt %d)", url, exc, attempt + 1)
        if attempt < retries:
            await asyncio.sleep(1 * (attempt + 1))
    return None


def _parse_klines(raw: list | None) -> list[dict]:
    """Parse raw Binance kline array into dicts."""
    if not raw:
        return []
    out = []
    for k in raw:
        o, h, l, c = float(k[1]), float(k[2]), float(k[3]), float(k[4])
        vol = float(k[5])
        qv = float(k[7])
        tbv = float(k[9])
        tbq = float(k[10])
        out.append({
            "ts": int(k[0]),
            "open": o, "high": h, "low": l, "close": c,
            "vol": vol, "quote_vol": qv,
            "taker_buy_vol": tbv, "taker_buy_quote": tbq,
            "taker_sell_quote": qv - tbq,
        })
    return out


def _ts_now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

async def get_all_futures_symbols(session: aiohttp.ClientSession) -> list[str]:
    """Return sorted list of all active USDT-M perpetual symbols."""
    info = await _fetch_json(session, f"{cfg.BINANCE_FAPI}/fapi/v1/exchangeInfo")
    if not info:
        return []
    symbols = [
        s["symbol"] for s in info["symbols"]
        if s.get("quoteAsset") == "USDT"
        and s.get("contractType") == "PERPETUAL"
        and s.get("status") == "TRADING"
    ]
    symbols = [s for s in symbols if s not in cfg.EXCLUDED_SYMBOLS]
    symbols.sort()
    return symbols


async def filter_by_oi(session: aiohttp.ClientSession,
                       symbols: list[str],
                       min_oi_usd: float = cfg.MIN_OI_USD) -> list[str]:
    """
    Filter symbols by minimum OI in USD.
    Uses 24h ticker (single bulk request) for prices, then batch-fetches OI.
    Returns only symbols with OI >= min_oi_usd.
    """
    if min_oi_usd <= 0:
        return symbols

    # 1. Get all prices in one request
    tickers = await _fetch_json(session, f"{cfg.BINANCE_FAPI}/fapi/v1/ticker/24hr")
    if not tickers:
        log.warning("Could not fetch tickers for OI filter, skipping filter")
        return symbols

    prices = {}
    for t in tickers:
        sym = t.get("symbol", "")
        if sym in symbols:
            prices[sym] = float(t.get("lastPrice", 0))

    # 2. Batch-fetch current OI (token-denominated)
    passed = []
    skipped = 0

    for i in range(0, len(symbols), cfg.BATCH_SIZE * 2):  # larger batches, lightweight call
        batch = symbols[i:i + cfg.BATCH_SIZE * 2]
        tasks = [
            _fetch_json(session, f"{cfg.BINANCE_FAPI}/fapi/v1/openInterest",
                        {"symbol": s})
            for s in batch
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        for sym, res in zip(batch, results):
            if isinstance(res, dict):
                oi_tokens = float(res.get("openInterest", 0))
                price = prices.get(sym, 0)
                oi_usd = oi_tokens * price
                if oi_usd >= min_oi_usd:
                    passed.append(sym)
                else:
                    skipped += 1
            else:
                skipped += 1

        if i + cfg.BATCH_SIZE * 2 < len(symbols):
            await asyncio.sleep(0.3)

    log.info("OI filter: %d passed (>=$%sM), %d skipped",
             len(passed), f"{min_oi_usd/1e6:.0f}", skipped)
    return passed


async def fetch_futures_klines(session: aiohttp.ClientSession,
                               symbol: str, interval: str = "15m",
                               limit: int = 200) -> list[dict]:
    """Fetch futures klines for *symbol*."""
    raw = await _fetch_json(
        session, f"{cfg.BINANCE_FAPI}/fapi/v1/klines",
        {"symbol": symbol, "interval": interval, "limit": limit},
    )
    return _parse_klines(raw)


async def fetch_spot_klines(session: aiohttp.ClientSession,
                            symbol: str, interval: str = "15m",
                            limit: int = 200) -> list[dict]:
    """Fetch spot klines for *symbol*."""
    raw = await _fetch_json(
        session, f"{cfg.BINANCE_SPOT}/api/v3/klines",
        {"symbol": symbol, "interval": interval, "limit": limit},
    )
    return _parse_klines(raw)


async def fetch_funding_rate(session: aiohttp.ClientSession,
                             symbol: str, limit: int = 100) -> list[dict]:
    """Recent funding rate snapshots."""
    data = await _fetch_json(
        session, f"{cfg.BINANCE_FAPI}/fapi/v1/fundingRate",
        {"symbol": symbol, "limit": limit},
    )
    if not data or not isinstance(data, list):
        return []
    return data


async def fetch_oi_history(session: aiohttp.ClientSession,
                           symbol: str, period: str = "1h",
                           limit: int = 100) -> list[dict]:
    """Open-interest history snapshots."""
    data = await _fetch_json(
        session, f"{cfg.BINANCE_FAPI}/futures/data/openInterestHist",
        {"symbol": symbol, "period": period, "limit": limit},
    )
    if not data or not isinstance(data, list):
        return []
    return data


async def fetch_ls_ratio(session: aiohttp.ClientSession,
                         symbol: str, period: str = "1h",
                         limit: int = 100) -> list[dict]:
    """Top trader long/short account ratio."""
    data = await _fetch_json(
        session, f"{cfg.BINANCE_FAPI}/futures/data/topLongShortAccountRatio",
        {"symbol": symbol, "period": period, "limit": limit},
    )
    if not data or not isinstance(data, list):
        return []
    return data


async def fetch_taker_ratio(session: aiohttp.ClientSession,
                            symbol: str, period: str = "1h",
                            limit: int = 100) -> list[dict]:
    """Taker long/short ratio."""
    data = await _fetch_json(
        session, f"{cfg.BINANCE_FAPI}/futures/data/takerlongshortRatio",
        {"symbol": symbol, "period": period, "limit": limit},
    )
    if not data or not isinstance(data, list):
        return []
    return data


# ---------------------------------------------------------------------------
# Batch fetcher -- gathers ALL data for a single symbol
# ---------------------------------------------------------------------------

async def fetch_symbol_data(session: aiohttp.ClientSession,
                            symbol: str,
                            include_supplementary: bool = True) -> dict:
    """
    Fetch all relevant data for *symbol*.

    Returns a dict keyed by data type.  When *include_supplementary* is False
    only klines are fetched (used after first run for the 15m refresh cycle).
    """
    tasks = {
        "klines_15m": fetch_futures_klines(session, symbol, "15m", 200),
        "klines_1h":  fetch_futures_klines(session, symbol, "1h", 100),
    }

    if include_supplementary:
        tasks.update({
            "klines_4h":   fetch_futures_klines(session, symbol, "4h", 50),
            "spot_1h":     fetch_spot_klines(session, symbol, "1h", 50),
            "funding":     fetch_funding_rate(session, symbol, 100),
            "oi_hist":     fetch_oi_history(session, symbol, "1h", 100),
            "ls_ratio":    fetch_ls_ratio(session, symbol, "1h", 50),
            "taker_ratio": fetch_taker_ratio(session, symbol, "1h", 50),
        })

    results = {}
    keys = list(tasks.keys())
    values = await asyncio.gather(*tasks.values(), return_exceptions=True)
    for k, v in zip(keys, values):
        results[k] = v if not isinstance(v, Exception) else []

    return results


async def fetch_all_symbols_data(
    session: aiohttp.ClientSession,
    symbols: list[str],
    include_supplementary: bool = True,
    progress_cb=None,
) -> dict[str, dict]:
    """
    Fetch data for every symbol in *symbols*, batched to respect rate limits.

    Returns {symbol: data_dict}.
    *progress_cb(scanned, total)* is called after each batch.
    """
    all_data: dict[str, dict] = {}
    total = len(symbols)
    scanned = 0

    for i in range(0, total, cfg.BATCH_SIZE):
        batch = symbols[i : i + cfg.BATCH_SIZE]
        results = await asyncio.gather(
            *[fetch_symbol_data(session, s, include_supplementary) for s in batch],
            return_exceptions=True,
        )
        for sym, res in zip(batch, results):
            if isinstance(res, dict):
                all_data[sym] = res
            else:
                log.warning("Failed to fetch data for %s: %s", sym, res)

        scanned += len(batch)
        if progress_cb:
            progress_cb(scanned, total)

        if i + cfg.BATCH_SIZE < total:
            await asyncio.sleep(cfg.BATCH_DELAY)

    return all_data
