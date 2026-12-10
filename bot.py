"""
Jio Recharge Checker — standalone Telegram bot.
Command: /check <number> <amount> <cc1> [cc2] ... [cc5]
Replaces api.py — calls RechargeChecker directly, no HTTP.

cc format: number|MM|YYYY|CVV
"""

import os
import re
import json
import time
import asyncio
import logging
import sys
from concurrent.futures import ThreadPoolExecutor

from dotenv import load_dotenv
from telegram import Update
from telegram.ext import (
    Application, CommandHandler, ContextTypes,
)

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
PROXIES_FILE = os.getenv("PROXIES_FILE", "proxies.txt")
DEFAULT_AMOUNT = os.getenv("DEFAULT_AMOUNT", "19")
MAX_CARDS = int(os.getenv("MAX_CARDS", "5"))

if not BOT_TOKEN:
    raise SystemExit("BOT_TOKEN missing in .env")
if not os.path.exists(PROXIES_FILE):
    raise SystemExit(f"PROXIES_FILE not found: {PROXIES_FILE}")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s :: %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("jio_bot")

# Deferred import — checker loads plans/proxies at __init__
from checker import RechargeChecker

checker = RechargeChecker(PROXIES_FILE)
_executor = ThreadPoolExecutor(max_workers=8)

AMOUNTS = ["19", "29", "49", "69", "98", "129", "155", "199", "219", "239",
           "299", "349", "399", "449", "499", "599", "719", "839", "999", "1499"]


# ═════════════════════════════════════════════════════════════════
#  CARD / PROXY PARSERS
# ═════════════════════════════════════════════════════════════════

def parse_cc(cc: str):
    """cc = number|MM|YYYY|CVV (or MM|YY). Returns dict or None."""
    parts = cc.strip().split("|")
    if len(parts) != 4:
        return None
    number, mm, yyyy, cvv = [p.strip() for p in parts]
    if len(yyyy) == 2:
        yyyy = "20" + yyyy
    if not (13 <= len(number) <= 19):
        return None
    if not (1 <= int(mm) <= 12):
        return None
    if not (3 <= len(cvv) <= 4):
        return None
    return {"number": number, "month": mm, "year": yyyy, "cvv": cvv,
            "formatted": f"{number}|{mm}|{yyyy}|{cvv}"}


def pick_proxy() -> str:
    """Rotate through the pool. One proxy per check."""
    return checker.pool.next()


# ═════════════════════════════════════════════════════════════════
#  SYNC → ASYNC WRAPPER
# ═════════════════════════════════════════════════════════════════

def _run_check(card_str: str, number: str, proxy: str, amount: str) -> dict:
    """Thread-pool callable. Wraps checker.check() which is sync."""
    try:
        return checker.check(card_str, number, proxy, amount)
    except Exception as e:
        return {
            "cc": card_str,
            "response": "error",
            "real-response": f"{type(e).__name__}: {str(e)[:180]}",
            "gateway": "unknown",
            "price": "?",
            "time": 0.0,
            "number": number,
        }


async def check_card(card_str: str, number: str, amount: str) -> dict:
    loop = asyncio.get_running_loop()
    proxy = pick_proxy()
    if not proxy:
        return {
            "cc": card_str, "response": "error",
            "real-response": "no proxy available in pool",
            "gateway": "unknown", "price": "?", "time": 0.0, "number": number,
        }
    return await loop.run_in_executor(_executor, _run_check, card_str, number, proxy, amount)


# ═════════════════════════════════════════════════════════════════
#  FORMATTER
# ═════════════════════════════════════════════════════════════════

EMOJI = {
    "charged": "✅", "approved": "🟢", "insufficient": "💰",
    "declined": "❌", "expired": "⏰", "cvv": "🔑",
    "invalid": "⚠️", "blocked": "🚫", "3d": "🔐",
    "3d_timeout": "⏱", "cancelled": "🟡", "error": "⚠️",
}


def fmt_result(r: dict) -> str:
    cat = r.get("response", "error")
    emoji = EMOJI.get(cat, "•")
    real = (r.get("real-response") or "-")[:120]
    gw = r.get("gateway", "?")
    tt = r.get("time", 0)
    price = r.get("price", "?")
    return (
        f"{emoji} `{r['cc']}` — *{cat.upper()}* ({tt:.1f}s)\n"
        f"   `{gw}` @ {price}\n"
        f"   {real}"
    )


# ═════════════════════════════════════════════════════════════════
#  COMMANDS
# ═════════════════════════════════════════════════════════════════

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "*Jio Recharge Checker Bot*\n\n"
        "*Usage:*\n"
        "`/check <number> <amount> <cc1> [cc2] ... [cc5]`\n\n"
        "*Example:*\n"
        "`/check 7667702392 19 4242424242424242|12|2027|123`\n\n"
        "*Card format:* `number|MM|YYYY|CVV`\n\n"
        f"*Amounts:* {', '.join(AMOUNTS)}\n"
        f"*Max cards per command:* {MAX_CARDS}\n"
        "*Proxy is mandatory (from pool).*",
        parse_mode="Markdown",
    )


async def cmd_health(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if OWNER_ID and update.effective_user.id != OWNER_ID:
        return
    pool_size = len(checker.pool)
    plan_count = len(checker.plans)
    await update.message.reply_text(
        f"✅ Bot alive\n"
        f"Proxies in pool: `{pool_size}`\n"
        f"Plans loaded: `{plan_count}`\n"
        f"Default amount: `₹{DEFAULT_AMOUNT}`",
        parse_mode="Markdown",
    )


async def cmd_check(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Usage: /check <number> <amount> <cc1> [cc2] ..."""
    if OWNER_ID and update.effective_user.id != OWNER_ID:
        return await update.message.reply_text("⛔ Not authorized.")

    args = list(ctx.args)
    if len(args) < 3:
        return await update.message.reply_text(
            "Usage: `/check <number> <amount> <cc1> [cc2] ...`",
            parse_mode="Markdown",
        )

    number = args[0].strip()
    amount = args[1].strip()

    # Validate number — Jio = 10 digits
    number_clean = re.sub(r"\D", "", number)
    if len(number_clean) == 12 and number_clean.startswith("91"):
        number_clean = number_clean[2:]
    if len(number_clean) != 10:
        return await update.message.reply_text(
            f"❌ Invalid phone number: `{number}` (need 10-digit Jio number)",
            parse_mode="Markdown",
        )

    # Validate amount is in plans
    if amount not in checker.plans:
        return await update.message.reply_text(
            f"❌ Amount ₹{amount} not available. Choose: {', '.join(AMOUNTS)}",
        )

    # Parse cards
    cards = []
    bad = 0
    for raw in args[2:]:
        c = parse_cc(raw)
        if c:
            cards.append(c)
        else:
            bad += 1

    if bad:
        await update.message.reply_text(f"⚠️ Skipped {bad} malformed card(s).")
    if not cards:
        return await update.message.reply_text("No valid cards.")
    if len(cards) > MAX_CARDS:
        return await update.message.reply_text(
            f"Max {MAX_CARDS} cards per command (got {len(cards)})."
        )

    msg = await update.message.reply_text(
        f"🔨 Checking {len(cards)} card(s) on `{number_clean}` @ ₹{amount}\n"
        f"Proxies: {len(checker.pool)} available",
        parse_mode="Markdown",
    )

    # Run all cards concurrently
    tasks = [
        check_card(c["formatted"], number_clean, amount) for c in cards
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    lines = []
    charged = 0
    live = 0
    for i, res in enumerate(results, 1):
        if isinstance(res, Exception):
            res = {
                "cc": cards[i-1]["formatted"],
                "response": "error",
                "real-response": f"{type(res).__name__}: {str(res)[:120]}",
                "gateway": "unknown", "price": "?", "time": 0.0, "number": number_clean,
            }
        cat = res.get("response", "error")
        if cat == "charged":
            charged += 1
        elif cat == "approved":
            live += 1
        lines.append(fmt_result(res))

    header = f"*{charged} charged, {live} approved* / {len(cards)} @ ₹{amount}\n\n"
    body = header + "\n".join(lines)

    if len(body) > 3900:
        body = body[:3900] + "\n…"

    try:
        await msg.edit_text(body, parse_mode="Markdown")
    except Exception as e:
        log.error(f"edit failed: {e}")
        await update.message.reply_text(body[:3900])


# ═════════════════════════════════════════════════════════════════
#  MAIN
# ═════════════════════════════════════════════════════════════════

def main():
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("health", cmd_health))
    app.add_handler(CommandHandler("check", cmd_check))

    log.info(f"jio_bot starting — {len(checker.pool)} proxies, {len(checker.plans)} plans")
    app.run_polling(drop_pending_updates=True, allowed_updates=["message"])


if __name__ == "__main__":
    main()