# altpulse

Rule-based signal scanner for Binance USDT-M perpetual futures.

## What it does

- Scores every Binance USDT-M perp against ~25 trigger flags (volume, funding, OI, L/S, taker flow, spot, OI/price divergence) every 15 minutes.
- Emits three actionable tiers: SETUP (watchlist), READY (entry hunt), FIRE (strong confluence).
- Pushes READY and FIRE alerts to Telegram, Discord, or both.
- Tuned for impulsive small-alt catches — majors (BTC, ETH, SOL) and gold-pegged tokens are excluded by default.

## Requirements

- Python 3.11+
- Outbound HTTPS to `fapi.binance.com`, `api.binance.com`, `api.telegram.org`, and `discord.com`.

## Create a Telegram bot (optional)

1. Open Telegram, message `@BotFather`, send `/newbot`, follow the prompts.
2. Save the bot token `@BotFather` gives you.
3. To get your chat ID: message `@userinfobot`, or send any message to your new bot, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser and copy the `chat.id` field.

## Create a Discord webhook (optional)

Channel settings → Integrations → Webhooks → New Webhook → copy the webhook URL.

## Install

Fresh Ubuntu/Debian:

```bash
sudo apt update && sudo apt install -y python3 python3-venv python3-pip git
```

Then:

```bash
git clone https://github.com/mridlll/altpulse.git
cd altpulse
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Configure

```bash
cp .env.example .env
# edit .env and fill in at least one of Telegram or Discord
```

At least one delivery channel (Telegram or Discord) must be configured. Both are supported simultaneously.

## Run

```bash
python -m altpulse
```

Expected output on startup:

```
[2026-01-01 00:00:00] INFO    altpulse.notify: Telegram notifications enabled (chat_id=...)
[2026-01-01 00:00:00] INFO    altpulse.notify: Discord notifications enabled
[2026-01-01 00:00:00] INFO    altpulse.scanner: Starting scan cycle
```

Add `--once` to run a single scan cycle and exit.

## Run as service (systemd)

Copy the unit file to `/etc/systemd/system/altpulse.service`, swap `YOUR_USER` for your Linux username:

```ini
[Unit]
Description=altpulse — rule-based signal scanner for Binance perpetuals
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=YOUR_USER
WorkingDirectory=/home/YOUR_USER/altpulse
EnvironmentFile=/home/YOUR_USER/altpulse/.env
ExecStart=/home/YOUR_USER/altpulse/.venv/bin/python -m altpulse
Restart=on-failure
RestartSec=10
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

Enable and start:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now altpulse
sudo journalctl -u altpulse -f
```

## Tuning notes

- Score thresholds: `SCORE_SETUP=16`, `SCORE_READY=22`, `SCORE_FIRE=30`.
- Only READY and FIRE signals are pushed to notification channels — SETUP is watchlist-only.
- Per `(symbol, direction)` cooldown is 4 hours so the same coin can't spam the same direction more than 6x/day.
- Majors and tokenized gold are filtered via `EXCLUDED_SYMBOLS` in `altpulse/config.py`. Extend that set to filter more large-caps if you only want small-alt coverage.

## Troubleshooting

- **Telegram silent.** Check `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`. Verify with `https://api.telegram.org/bot<TOKEN>/getUpdates` — if you get `{"ok":true,"result":[]}`, you need to send a message to the bot first so it has a chat to reply into.
- **Discord silent.** Check the webhook URL — a 401 in logs means it was revoked. Regenerate from channel settings.
- **No symbols scanned.** Binance blocks some hosting regions (notably parts of the US and restricted jurisdictions). Move to a VPS outside those regions.
- **Database locked.** Only one `python -m altpulse` process per working directory — they share `altpulse/signals.db`.

## License

MIT
