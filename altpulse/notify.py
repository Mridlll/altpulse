"""
Notification module for the signal scanner.

Sends alerts to Telegram and Discord when signals are detected.
Silently no-ops when credentials are not configured.

Config (environment variables or .env):
    TELEGRAM_BOT_TOKEN   - Bot token from @BotFather
    TELEGRAM_CHAT_ID     - Target chat/channel ID
    DISCORD_WEBHOOK_URL  - Discord webhook (also in config.py)
"""

import asyncio
import logging
import os
import time
from datetime import datetime, timezone
from typing import Optional

import aiohttp

from . import config as cfg

log = logging.getLogger("altpulse.notify")

# ---------------------------------------------------------------------------
# Runtime state
# ---------------------------------------------------------------------------

_bot_token: Optional[str] = None
_chat_id: Optional[str] = None
_configured: bool = False
_discord_webhook: Optional[str] = None
_discord_configured: bool = False

# Rate limiting: max 20 messages per 60 seconds (Telegram limit)
_send_timestamps: list[float] = []
_RATE_LIMIT_COUNT = 20
_RATE_LIMIT_WINDOW = 60.0

_TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"
_MAX_MESSAGE_LEN = 4096


# ---------------------------------------------------------------------------
# Initialisation
# ---------------------------------------------------------------------------

def init_from_env():
    """
    Load credentials from environment (or already-loaded .env).
    Call once at startup after .env has been read into os.environ.
    """
    global _bot_token, _chat_id, _configured, _discord_webhook, _discord_configured

    _bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    _chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    if _bot_token and _chat_id:
        _configured = True
        log.info("Telegram notifications enabled (chat_id=%s)", _chat_id)
    else:
        _configured = False
        log.info("Telegram not configured - notifications disabled")

    _discord_webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip() or getattr(cfg, "DISCORD_WEBHOOK_URL", "")
    if _discord_webhook:
        _discord_configured = True
        log.info("Discord notifications enabled")
    else:
        _discord_configured = False


def is_configured() -> bool:
    return _configured or _discord_configured


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------

def _can_send() -> bool:
    """Return True if we are within rate limits."""
    now = time.monotonic()
    # Drop timestamps older than the window
    cutoff = now - _RATE_LIMIT_WINDOW
    while _send_timestamps and _send_timestamps[0] < cutoff:
        _send_timestamps.pop(0)
    return len(_send_timestamps) < _RATE_LIMIT_COUNT


def _record_send():
    _send_timestamps.append(time.monotonic())


# ---------------------------------------------------------------------------
# Low-level send
# ---------------------------------------------------------------------------

async def _send_message(session: aiohttp.ClientSession, text: str) -> bool:
    """
    Send one message to the configured Telegram chat.
    Returns True on success, False on failure (never raises).
    """
    if not _configured:
        return False
    if not _can_send():
        log.warning("Telegram rate limit reached - skipping message")
        return False

    url = _TELEGRAM_API.format(token=_bot_token)
    payload = {
        "chat_id": _chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }

    try:
        async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status == 200:
                _record_send()
                return True
            body = await resp.text()
            log.warning("Telegram API error %d: %s", resp.status, body[:200])
            return False
    except asyncio.TimeoutError:
        log.warning("Telegram request timed out")
        return False
    except Exception as exc:
        log.warning("Telegram send failed: %s", exc)
        return False


# ---------------------------------------------------------------------------
# Message formatting
# ---------------------------------------------------------------------------

def _level_tag(level: str) -> str:
    tags = {
        "FIRE":  "[FIRE]",
        "READY": "[READY]",
        "SETUP": "[SETUP]",
    }
    return tags.get(level, "[?]")


def _format_price(price: float) -> str:
    if price == 0:
        return "N/A"
    if price >= 1000:
        return f"${price:,.2f}"
    if price >= 1:
        return f"${price:.4f}"
    return f"${price:.6f}"


def _format_signal(r: dict) -> str:
    """Format one signal result dict into a Telegram message string."""
    sym    = r["symbol"]
    level  = r.get("signal_level", "SETUP")
    bias   = r["direction_bias"]
    score  = r["max_score"]
    t      = r["triggers"]
    price  = t.get("last_close", 0)

    tag = _level_tag(level)
    lines = [
        f"<b>{tag} {sym} - {bias}</b>",
        f"Score: {score:.1f} | Price: {_format_price(price)}",
        "",
    ]

    # Top 3 active triggers for dominant direction
    if bias == "UP":
        top_trigs = r.get("active_triggers_up", [])[:3]
    else:
        top_trigs = r.get("active_triggers_down", [])[:3]

    if top_trigs:
        lines.append("Triggers:")
        # Build human-readable trigger labels
        for key, weight in top_trigs:
            label = _trigger_label(key)
            lines.append(f"  - {label} ({weight:.1f})")
        lines.append("")

    # OI divergence detail (if present)
    div_level = None
    if t.get("oi_price_div_extreme"):
        div_level = "extreme"
    elif t.get("oi_price_div_strong"):
        div_level = "strong"
    elif t.get("oi_price_div_moderate"):
        div_level = "moderate"

    if div_level:
        oi_chg  = t.get("oi_change_pct", 0)
        rng     = t.get("price_range_24h_pct", 0) or t.get("price_range_12h_pct", 0)
        dur     = t.get("oi_div_duration_hours", 0)
        sq_up   = t.get("oi_div_squeeze_up", False)
        sq_down = t.get("oi_div_squeeze_down", False)
        squeeze = "Long squeeze -> DOWN" if sq_down else ("Short squeeze -> UP" if sq_up else "N/A")
        lines.append(f"OI Divergence ({div_level}): {oi_chg:+.1f}% OI vs {rng:.1f}% range")
        if dur:
            lines.append(f"Duration: ~{int(dur)}h")
        lines.append(f"Direction: {squeeze}")

    ts = datetime.now(timezone.utc).strftime("%H:%M UTC")
    lines.append(f"\n<i>{ts}</i>")

    return "\n".join(lines)


def _format_oi_div_signal(r: dict) -> str:
    """Format a standalone OI divergence notification."""
    sym  = r["symbol"]
    t    = r["triggers"]
    bias = r["direction_bias"]

    oi_chg  = t.get("oi_change_pct", 0)
    rng     = t.get("price_range_24h_pct", 0) or t.get("price_range_12h_pct", 0)
    ds      = t.get("oi_div_score", 0)
    dur     = t.get("oi_div_duration_hours", 0)
    sq_up   = t.get("oi_div_squeeze_up", False)
    sq_down = t.get("oi_div_squeeze_down", False)
    squeeze = "Long squeeze -> DOWN" if sq_down else ("Short squeeze -> UP" if sq_up else "accumulating")
    price   = t.get("last_close", 0)

    level_str = "extreme" if t.get("oi_price_div_extreme") else \
                "strong"  if t.get("oi_price_div_strong")  else "moderate"

    ts = datetime.now(timezone.utc).strftime("%H:%M UTC")
    return (
        f"<b>[OI DIV] {sym} - {level_str.upper()}</b>\n"
        f"Score: {ds:.1f} | Price: {_format_price(price)}\n"
        f"\n"
        f"OI Change: {oi_chg:+.1f}% | Range: {rng:.1f}%\n"
        f"Duration: ~{int(dur)}h | Direction: {squeeze}\n"
        f"\n"
        f"<i>{ts}</i>"
    )


def _format_scan_summary(
    total_symbols: int,
    elapsed: float,
    fire_count: int,
    ready_count: int,
    setup_count: int,
    oi_div_count: int,
    top_results: list[dict],
) -> str:
    """Format the brief scan-cycle summary message."""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        f"<b>-- Scan Complete --</b>",
        f"{total_symbols} symbols | {elapsed:.1f}s",
        f"",
        f"FIRE: {fire_count} | READY: {ready_count} | SETUP: {setup_count}",
        f"OI Divergence: {oi_div_count} coin{'s' if oi_div_count != 1 else ''}",
        f"",
        f"Top 3:",
    ]

    for i, r in enumerate(top_results[:3], 1):
        sym   = r["symbol"]
        bias  = r["direction_bias"]
        score = r["max_score"]
        lines.append(f"  {i}. {sym} {bias} {score:.1f}")

    lines.append(f"\n<i>{ts}</i>")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Trigger human-readable labels
# ---------------------------------------------------------------------------

_TRIGGER_LABELS: dict[str, str] = {
    # Volume
    "vol_building":               "Volume building",
    "vol_compressing":            "Volume compressing",
    "vol_declining":              "Volume declining",
    # ATR / BB
    "atr_compressing":            "ATR compressing",
    "bb_narrowing":               "Bollinger Bands narrowing",
    # Consolidation
    "was_consolidating":          "Was consolidating",
    # Funding
    "funding_very_extreme_pos":   "Funding very extreme positive",
    "funding_very_extreme_neg":   "Funding very extreme negative",
    "funding_extreme_pos":        "Funding extreme positive",
    "funding_extreme_neg":        "Funding extreme negative",
    "funding_sign_flip":          "Funding sign flip",
    "funding_trending_up":        "Funding trending up",
    "funding_trending_down":      "Funding trending down",
    # OI level
    "oi_building_strong":         "OI building strong",
    "oi_declining_strong":        "OI declining strong",
    "oi_building":                "OI building",
    "oi_declining":               "OI declining",
    # L/S ratio
    "ls_extreme_long":            "L/S extreme long",
    "ls_extreme_short":           "L/S extreme short",
    "ls_long_heavy":              "L/S long heavy",
    "ls_short_heavy":             "L/S short heavy",
    "ls_trending_longer":         "L/S trending longer",
    "ls_trending_shorter":        "L/S trending shorter",
    # Taker
    "taker_strong_buy":           "Taker strong buy",
    "taker_strong_sell":          "Taker strong sell",
    "taker_buy_dominant":         "Taker buy dominant",
    "taker_sell_dominant":        "Taker sell dominant",
    "taker_imbalance_growing":    "Taker imbalance growing",
    "taker_buy_imbalance":        "Taker buy imbalance",
    # Spot
    "spot_leading":               "Spot volume leading",
    "spot_accumulating":          "Spot accumulating",
    "spot_distributing":          "Spot distributing",
    # Premium
    "premium_trending_up":        "Premium trending up",
    "premium_trending_down":      "Premium trending down",
    # OI divergence
    "oi_price_div_extreme":       "OI/Price divergence extreme",
    "oi_price_div_strong":        "OI/Price divergence strong",
    "oi_price_div_moderate":      "OI/Price divergence moderate",
    "oi_div_squeeze_up":          "OI div squeeze UP",
    "oi_div_squeeze_down":        "OI div squeeze DOWN",
}


def _trigger_label(key: str) -> str:
    return _TRIGGER_LABELS.get(key, key.replace("_", " ").title())


# ---------------------------------------------------------------------------
# Batching helpers
# ---------------------------------------------------------------------------

def _split_into_batches(messages: list[str], max_len: int = _MAX_MESSAGE_LEN) -> list[str]:
    """
    Combine messages into as few Telegram messages as possible,
    respecting the max_len limit. Uses a blank line as separator.
    """
    batches: list[str] = []
    current_parts: list[str] = []
    current_len = 0
    separator = "\n\n---\n\n"
    sep_len = len(separator)

    for msg in messages:
        needed = len(msg) + (sep_len + current_len if current_parts else 0)
        if current_parts and needed > max_len:
            # Flush current batch
            batches.append(separator.join(current_parts))
            current_parts = [msg]
            current_len = len(msg)
        else:
            current_parts.append(msg)
            current_len += len(msg) + (sep_len if len(current_parts) > 1 else 0)

    if current_parts:
        batches.append(separator.join(current_parts))

    return batches


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

async def send_signal_alerts(
    session: aiohttp.ClientSession,
    new_signals: list[dict],
) -> None:
    """
    Send Telegram alerts for new signals according to notification config.

    Sends:
      - Individual messages for FIRE signals (cfg.NOTIFY_FIRE)
      - Individual messages for READY signals (cfg.NOTIFY_READY)
      - SETUP signals are skipped individually (cfg.NOTIFY_SETUP is False)
      - OI divergence signals that are NOT already in FIRE/READY (cfg.NOTIFY_OI_DIVERGENCE)
    """
    if not _configured or not new_signals:
        return

    messages_to_send: list[str] = []
    already_notified_syms: set[str] = set()

    # Group signals by level
    fire  = [r for r in new_signals if r.get("signal_level") == "FIRE"]
    ready = [r for r in new_signals if r.get("signal_level") == "READY"]

    # Format FIRE signals
    if cfg.NOTIFY_FIRE:
        for r in fire:
            messages_to_send.append(_format_signal(r))
            already_notified_syms.add(r["symbol"])

    # Format READY signals
    if cfg.NOTIFY_READY:
        for r in ready:
            messages_to_send.append(_format_signal(r))
            already_notified_syms.add(r["symbol"])

    # OI divergence notifications for coins not already notified
    if cfg.NOTIFY_OI_DIVERGENCE:
        for r in new_signals:
            if r["symbol"] in already_notified_syms:
                continue
            t = r["triggers"]
            has_div = (t.get("oi_price_div_moderate")
                       or t.get("oi_price_div_strong")
                       or t.get("oi_price_div_extreme"))
            if has_div:
                messages_to_send.append(_format_oi_div_signal(r))

    if not messages_to_send:
        return

    # Batch and send to Telegram
    batches = _split_into_batches(messages_to_send)
    for batch in batches:
        await _send_message(session, batch)

    # Send to Discord
    if _discord_configured:
        discord_embeds = []
        for r in fire + ready:
            discord_embeds.append(_format_discord_signal(r))
        # Discord allows max 10 embeds per message
        for i in range(0, len(discord_embeds), 10):
            await _send_discord(session, None, discord_embeds[i:i+10])


async def send_scan_summary(
    session: aiohttp.ClientSession,
    all_results: list[dict],
    new_signals: list[dict],
    elapsed: float,
    total_symbols: int,
) -> None:
    """
    Send a brief scan summary after each cycle.
    Only sends if there are ALERT or STRONG new signals (per config).
    """
    if not _configured or not cfg.NOTIFY_SCAN_SUMMARY:
        return

    # Count new signals by level
    fire_new  = sum(1 for r in new_signals if r.get("signal_level") == "FIRE")
    ready_new = sum(1 for r in new_signals if r.get("signal_level") == "READY")

    # Only send summary if there are notable signals
    if fire_new == 0 and ready_new == 0:
        return

    # Count all current-cycle signals (all_results includes non-new)
    fire_all  = sum(1 for r in all_results if r.get("signal_level") == "FIRE")
    ready_all = sum(1 for r in all_results if r.get("signal_level") == "READY")
    setup_all = sum(1 for r in all_results if r.get("signal_level") == "SETUP")
    oi_div_all = sum(1 for r in all_results
                     if r["triggers"].get("oi_price_div_moderate")
                     or r["triggers"].get("oi_price_div_strong")
                     or r["triggers"].get("oi_price_div_extreme"))

    msg = _format_scan_summary(
        total_symbols=total_symbols,
        elapsed=elapsed,
        fire_count=fire_all,
        ready_count=ready_all,
        setup_count=setup_all,
        oi_div_count=oi_div_all,
        top_results=all_results[:3],
    )

    await _send_message(session, msg)

    # Discord summary
    if _discord_configured:
        embed = _format_discord_summary(total_symbols, elapsed, fire_all,
                                        ready_all, setup_all, oi_div_all,
                                        all_results[:5])
        await _send_discord(session, None, [embed])


# ---------------------------------------------------------------------------
# Discord webhook
# ---------------------------------------------------------------------------

async def _send_discord(session: aiohttp.ClientSession, content: str,
                        embeds: list[dict] | None = None) -> bool:
    """Send a message to Discord via webhook."""
    if not _discord_configured:
        return False

    payload = {}
    if content:
        payload["content"] = content[:2000]
    if embeds:
        payload["embeds"] = embeds[:10]

    try:
        async with session.post(_discord_webhook, json=payload,
                                timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status in (200, 204):
                return True
            body = await resp.text()
            log.warning("Discord webhook error %d: %s", resp.status, body[:200])
            return False
    except Exception as exc:
        log.warning("Discord send failed: %s", exc)
        return False


def _format_discord_signal(r: dict) -> dict:
    """Format a signal as a Discord embed."""
    sym = r["symbol"]
    level = r.get("signal_level", "SETUP")
    bias = r["direction_bias"]
    score = r["max_score"]
    t = r["triggers"]
    price = t.get("last_close", 0)

    colors = {"FIRE": 0xFF4500, "READY": 0xFFA500, "SETUP": 0x3498DB}
    arrows = {"UP": "UP", "DOWN": "DOWN", "NEUTRAL": "NEUTRAL"}

    if bias == "UP":
        top_trigs = r.get("active_triggers_up", [])[:3]
    else:
        top_trigs = r.get("active_triggers_down", [])[:3]

    trig_lines = "\n".join(f"- {_trigger_label(k)} ({w:.1f})" for k, w in top_trigs)

    fields = [
        {"name": "Score", "value": f"{score:.1f}", "inline": True},
        {"name": "Direction", "value": arrows.get(bias, bias), "inline": True},
        {"name": "Price", "value": _format_price(price), "inline": True},
    ]

    if trig_lines:
        fields.append({"name": "Triggers", "value": trig_lines, "inline": False})

    # OI divergence
    if t.get("oi_price_div_moderate") or t.get("oi_price_div_strong") or t.get("oi_price_div_extreme"):
        oi_chg = t.get("oi_change_pct", 0)
        rng = t.get("price_range_24h_pct", 0) or t.get("price_range_12h_pct", 0)
        sq = "Long squeeze -> DOWN" if t.get("oi_div_squeeze_down") else ("Short squeeze -> UP" if t.get("oi_div_squeeze_up") else "-")
        fields.append({"name": "OI Divergence", "value": f"OI: {oi_chg:+.1f}% | Range: {rng:.1f}%\n{sq}", "inline": False})

    funding = t.get("funding_avg", 0)
    oi_chg = t.get("oi_change_pct", 0)
    ls = t.get("ls_ratio_avg", 1)
    taker = t.get("taker_ratio_avg", 1)
    fields.append({"name": "Indicators", "value": f"Fund: {funding*100:+.4f}% | OI: {oi_chg:+.1f}% | L/S: {ls:.2f} | Taker: {taker:.2f}", "inline": False})

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    return {
        "title": f"[{level}] {sym} - {bias}",
        "color": colors.get(level, 0x808080),
        "fields": fields,
        "footer": {"text": ts},
    }


def _format_discord_summary(total_symbols, elapsed, fire_count, ready_count,
                            setup_count, oi_div_count, top_results):
    """Format scan summary as Discord embed."""
    top_lines = "\n".join(f"{i}. {r['symbol']} {r['direction_bias']} {r['max_score']:.1f}"
                          for i, r in enumerate(top_results[:5], 1))
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return {
        "title": "Scan Complete",
        "color": 0x2ECC71,
        "fields": [
            {"name": "Stats", "value": f"{total_symbols} symbols | {elapsed:.1f}s", "inline": True},
            {"name": "Signals", "value": f"FIRE: {fire_count} | READY: {ready_count} | SETUP: {setup_count}", "inline": True},
            {"name": "OI Divergence", "value": f"{oi_div_count} coins", "inline": True},
            {"name": "Top 5", "value": top_lines or "None", "inline": False},
        ],
        "footer": {"text": ts},
    }


def _format_discord_rvol(symbol, price, rvol, pct_change_5m, direction, score, level):
    """Format RVOL spike alert as Discord embed."""
    ts = datetime.now(timezone.utc).strftime("%H:%M UTC")
    return {
        "title": f"RVOL SPIKE - {symbol} {direction}",
        "color": 0xFF0000 if level == "FIRE" else 0xFFA500,
        "fields": [
            {"name": "Price", "value": _format_price(price), "inline": True},
            {"name": "RVOL", "value": f"{rvol:.1f}x", "inline": True},
            {"name": "5m Change", "value": f"{pct_change_5m:+.2f}%", "inline": True},
            {"name": "Signal", "value": f"[{level}] Score: {score:.1f}", "inline": True},
        ],
        "footer": {"text": f"Pre-condition signal + volume confirmation | {ts}"},
    }


# ---------------------------------------------------------------------------
# Dual-send helpers (Telegram + Discord)
# ---------------------------------------------------------------------------

async def _send_both(session: aiohttp.ClientSession, tg_text: str,
                     discord_embeds: list[dict]):
    """Send to both Telegram and Discord."""
    tasks = []
    if _configured and tg_text:
        tasks.append(_send_message(session, tg_text))
    if _discord_configured and discord_embeds:
        tasks.append(_send_discord(session, None, discord_embeds))
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


# ---------------------------------------------------------------------------
# RVOL alert
# ---------------------------------------------------------------------------

async def send_rvol_alert(session: aiohttp.ClientSession, symbol: str,
                          price: float, rvol: float, pct_change_5m: float,
                          direction: str, score: float, level: str):
    """Send RVOL spike alert to both Telegram and Discord."""
    ts = datetime.now(timezone.utc).strftime("%H:%M UTC")

    tg_text = (
        f"<b>RVOL SPIKE - {symbol} {direction}</b>\n"
        f"Price: {_format_price(price)} | RVOL: {rvol:.1f}x | 5m: {pct_change_5m:+.2f}%\n"
        f"Signal: [{level}] Score: {score:.1f}\n"
        f"\n<i>Pre-condition + volume confirmation | {ts}</i>"
    )

    embed = _format_discord_rvol(symbol, price, rvol, pct_change_5m, direction, score, level)
    await _send_both(session, tg_text, [embed])
