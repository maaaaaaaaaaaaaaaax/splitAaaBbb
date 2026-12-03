#!/usr/bin/env python3
"""Flatshare expense bot for two people: Aaa and Bbb."""

import logging
import os
import re
import sqlite3
from datetime import datetime
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from functools import wraps
from pathlib import Path

from dotenv import load_dotenv
from telegram import BotCommand, Update
from telegram.ext import Application, CommandHandler, ContextTypes

load_dotenv()
TOKEN = os.environ["BOT_TOKEN"]
CURRENCY = os.getenv("CURRENCY", "EUR")
DB_PATH = os.getenv("DB_PATH", str(Path(__file__).with_name("flat.db")))
NAMES = ("aaa", "bbb")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("splitbot")

HELP = """Flat expenses for Aaa and Bbb.

/add 24.50 groceries
   you paid 24.50, split 50/50 (default)
/add 60 internet bbb 2/3
   you paid 60, Bbb's share is 2/3, Aaa's is 1/3
/add 30 pizza aaa 70%
   Aaa's share is 70%, Bbb's is 30%
/add 15 present for aaa aaa 100%
   Aaa's share is everything
/add 12 taxi by bbb
   Bbb paid (log it for someone else)

/edit 3 +5  change entry 3 (also -10, 30, bbb 2/3, by aaa)
/edit 3  show entry 3 and all edit options

/balance  who owes whom
/history  last 10 entries
/undo  delete the last entry
/delete 12  delete entry number 12
/settle  record that the balance was paid back

First time: /iam aaa or /iam bbb"""


# ---------- storage ----------
def query(sql, args=()):
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(sql, args).fetchall()
        con.commit()
        return rows
    finally:
        con.close()


def insert(sql, args=()):
    con = sqlite3.connect(DB_PATH)
    try:
        cur = con.execute(sql, args)
        con.commit()
        return cur.lastrowid
    finally:
        con.close()


def init_db():
    con = sqlite3.connect(DB_PATH)
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS users(
            name TEXT PRIMARY KEY,
            tg_id INTEGER UNIQUE NOT NULL,
            chat_id INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS expenses(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            payer TEXT NOT NULL,
            amount INTEGER NOT NULL,
            share_aaa INTEGER NOT NULL,
            share_bbb INTEGER NOT NULL,
            descr TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL DEFAULT 'expense'
        );
        """
    )
    con.commit()
    con.close()


# ---------- helpers ----------
def cap(name):
    return name.capitalize()


def other(name):
    return "bbb" if name == "aaa" else "aaa"


def money(cents):
    cents = abs(cents)
    return f"{cents // 100}.{cents % 100:02d} {CURRENCY}"


def parse_amount(tok):
    try:
        d = Decimal(tok.replace(",", "."))
    except InvalidOperation:
        raise ValueError(f"'{tok}' is not an amount.") from None
    cents = int((d * 100).quantize(Decimal(1)))
    if cents <= 0:
        raise ValueError("Amount must be greater than 0.")
    return cents


SHARE_RE = re.compile(r"^(?:(\d+(?:[.,]\d+)?)%|(\d+)/(\d+))$")


def parse_share(tok):
    """'50%' or '2/3' -> Fraction, else None."""
    m = SHARE_RE.match(tok)
    if not m:
        return None
    if m.group(1):
        f = Fraction(Decimal(m.group(1).replace(",", "."))) / 100
    else:
        if int(m.group(3)) == 0:
            return None
        f = Fraction(int(m.group(2)), int(m.group(3)))
    return f if 0 <= f <= 1 else None


def parse_tail(tokens):
    """Pull 'by <name>' and '<name> <share>' out of the tokens.

    Returns (payer or None, aaa_fraction or None, description).
    """
    payer = None
    aaa_frac = None
    descr = []
    i = 0
    while i < len(tokens):
        t = tokens[i].lower()
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        if t == "by" and nxt and nxt.lower() in NAMES:
            payer = nxt.lower()
            i += 2
            continue
        if t in NAMES and nxt is not None:
            f = parse_share(nxt)
            if f is not None:
                aaa_frac = f if t == "aaa" else 1 - f
                i += 2
                continue
        descr.append(tokens[i])
        i += 1
    return payer, aaa_frac, " ".join(descr)


def split_shares(amount, aaa_frac):
    share_aaa = round(Fraction(amount) * aaa_frac)
    return share_aaa, amount - share_aaa


def parse_add(args, sender):
    if not args:
        raise ValueError("Usage: /add 24.50 groceries [bbb 2/3] [by bbb]")
    amount = parse_amount(args[0])
    payer, frac, descr = parse_tail(args[1:])
    ss, sm = split_shares(amount, Fraction(1, 2) if frac is None else frac)
    return payer or sender, amount, ss, sm, descr


AMOUNT_EDIT_RE = re.compile(r"^([+-]?)(\d+(?:[.,]\d+)?)$")


def parse_edit(args, row):
    """Apply edit arguments to an existing entry.

    Returns (payer, amount, share_aaa, share_bbb, descr), or None if args is empty.
    """
    if not args:
        return None
    amount = row["amount"]
    rest = args
    m = AMOUNT_EDIT_RE.match(args[0])
    if m:
        cents = parse_amount(m.group(2))
        amount = {"+": amount + cents, "-": amount - cents}.get(m.group(1), cents)
        if amount <= 0:
            raise ValueError(
                f"That would make the amount 0 or less. Use /delete {row['id']} to remove it."
            )
        rest = args[1:]
    payer, frac, descr = parse_tail(rest)
    if frac is None:  # keep the existing split ratio when only the amount changes
        frac = Fraction(row["share_aaa"], row["amount"])
    ss, sm = split_shares(amount, frac)
    return payer or row["payer"], amount, ss, sm, descr or row["descr"]


def entry_text(payer, amount, ss, sm, descr):
    total = ss + sm
    pct = f"{ss * 100 / total:.1f}".rstrip("0").rstrip(".")
    pct_bbb = f"{sm * 100 / total:.1f}".rstrip("0").rstrip(".")
    return (
        f"{cap(payer)} paid {money(amount)}"
        + (f" for {descr}" if descr else "")
        + f"\n   Aaa {money(ss)} ({pct}%) / Bbb {money(sm)} ({pct_bbb}%)"
    )


def net_aaa():
    """Positive: Aaa is owed money. Negative: Aaa owes money."""
    r = query(
        """SELECT COALESCE(SUM(CASE WHEN payer='aaa' THEN amount ELSE 0 END
                              - share_aaa), 0) AS n FROM expenses"""
    )
    return r[0]["n"]


def balance_text():
    n = net_aaa()
    if n == 0:
        return "All settled."
    if n > 0:
        return f"Bbb owes Aaa {money(n)}."
    return f"Aaa owes Bbb {money(n)}."


async def notify(update, context, me, text):
    """Tell the other person if they use a different chat."""
    rows = query("SELECT chat_id FROM users WHERE name=?", (other(me),))
    if rows and rows[0]["chat_id"] != chat_id_of(update):
        try:
            await context.bot.send_message(rows[0]["chat_id"], f"{cap(me)}: {text}")
        except Exception as e:
            log.warning("notify failed: %s", e)


def chat_id_of(update: Update) -> int:
    chat = update.effective_chat
    if chat is None:
        raise RuntimeError("update has no chat")
    return chat.id


def user_id_of(update: Update) -> int:
    user = update.effective_user
    if user is None:
        raise RuntimeError("update has no user")
    return user.id


async def reply(update: Update, text: str) -> None:
    msg = update.effective_message
    if msg is not None:
        await msg.reply_text(text)


def sent_at(update: Update) -> datetime:
    """When the user actually sent the message (local time), not when we process it."""
    msg = update.effective_message
    when = msg.date if msg is not None else datetime.now().astimezone()
    return when.astimezone()


def ts_of(update: Update) -> str:
    return sent_at(update).strftime("%Y-%m-%d %H:%M:%S")


def late_note(update: Update) -> str:
    """Short hint when a message was sent while the bot was offline."""
    sent = sent_at(update)
    if (datetime.now().astimezone() - sent).total_seconds() < 120:
        return ""
    return f"\n(sent {sent:%d %b %H:%M}, processed after restart)"


def member(fn):
    @wraps(fn)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        uid = user_id_of(update)
        rows = query("SELECT name FROM users WHERE tg_id=?", (uid,))
        if not rows:
            await reply(update, "Not registered. Use /iam aaa or /iam bbb.")
            return
        query("UPDATE users SET chat_id=? WHERE tg_id=?", (chat_id_of(update), uid))
        await fn(update, context, rows[0]["name"])

    return wrapper


# ---------- commands ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await reply(update, HELP)


async def iam(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = user_id_of(update)
    mine = query("SELECT name FROM users WHERE tg_id=?", (uid,))
    if mine:
        await reply(update, f"You are already {cap(mine[0]['name'])}.")
        return
    if not context.args or context.args[0].lower() not in NAMES:
        await reply(update, "Use /iam aaa or /iam bbb.")
        return
    name = context.args[0].lower()
    if query("SELECT 1 FROM users WHERE name=?", (name,)):
        await reply(update, f"{cap(name)} is already taken.")
        return
    insert(
        "INSERT INTO users(name, tg_id, chat_id) VALUES (?,?,?)",
        (name, uid, chat_id_of(update)),
    )
    await reply(update, f"Hi {cap(name)}. Try /help.")


@member
async def add(update, context, me):
    try:
        payer, amount, ss, sm, descr = parse_add(context.args, me)
    except ValueError as e:
        await reply(update, str(e))
        return
    eid = insert(
        "INSERT INTO expenses(ts, payer, amount, share_aaa, share_bbb, descr) "
        "VALUES (?,?,?,?,?,?)",
        (ts_of(update), payer, amount, ss, sm, descr),
    )
    msg = (
        f"#{eid} {cap(payer)} paid {money(amount)}"
        + (f" for {descr}" if descr else "")
        + f"\nSplit: Aaa {money(ss)} / Bbb {money(sm)}"
        + f"\n{balance_text()}"
        + late_note(update)
    )
    await reply(update, msg)
    await notify(update, context, me, msg)


EDIT_HELP = """Change it with:
/edit {i} +5   add 5 to the amount
/edit {i} -10   take 10 off
/edit {i} 30   set the amount to 30
/edit {i} bbb 2/3   change the split (also 70%)
/edit {i} by aaa   change who paid
/edit {i} pizza night   change the description
Combine them: /edit {i} +5 bbb 70%
Without a number, /edit changes the last entry: /edit -10"""


@member
async def edit(update, context, me):
    args = list(context.args or [])
    eid = None
    if args and re.fullmatch(r"#?\d+", args[0]):
        eid = int(args[0].lstrip("#"))
        args = args[1:]
    if eid is None:
        last = query("SELECT id FROM expenses ORDER BY id DESC LIMIT 1")
        if not last:
            await reply(update, "No entries yet.")
            return
        eid = last[0]["id"]
    rows = query("SELECT * FROM expenses WHERE id=?", (eid,))
    if not rows:
        await reply(update, f"No entry #{eid}. See /history.")
        return
    row = rows[0]
    if row["kind"] == "settle":
        await reply(update, f"#{eid} is a settlement. Use /delete {eid}, then /settle again.")
        return
    old = entry_text(
        row["payer"], row["amount"], row["share_aaa"], row["share_bbb"], row["descr"]
    )
    try:
        new = parse_edit(args, row)
    except ValueError as e:
        await reply(update, str(e))
        return
    if new is None:
        await reply(update, f"#{eid} {old}\n\n" + EDIT_HELP.format(i=eid))
        return
    query(
        "UPDATE expenses SET payer=?, amount=?, share_aaa=?, share_bbb=?, descr=? WHERE id=?",
        (*new, eid),
    )
    msg = (
        f"Edited #{eid}\nBefore: {old}\nAfter: {entry_text(*new)}\n"
        f"{balance_text()}{late_note(update)}"
    )
    await reply(update, msg)
    await notify(update, context, me, msg)


@member
async def balance(update, context, me):
    await reply(update, balance_text())


@member
async def history(update, context, me):
    rows = query("SELECT * FROM expenses ORDER BY id DESC LIMIT 10")
    if not rows:
        await reply(update, "No entries yet.")
        return
    lines = []
    for r in rows:
        tag = "settle" if r["kind"] == "settle" else (r["descr"] or "-")
        lines.append(
            f"#{r['id']} {r['ts'][:10]} {cap(r['payer'])} {money(r['amount'])} {tag} "
            f"(S {money(r['share_aaa'])} / M {money(r['share_bbb'])})"
        )
    await reply(update, "\n".join(lines))


async def _delete(update, context, me, eid):
    rows = query("SELECT * FROM expenses WHERE id=?", (eid,))
    if not rows:
        await reply(update, "No such entry.")
        return
    r = rows[0]
    query("DELETE FROM expenses WHERE id=?", (eid,))
    msg = f"Deleted #{eid} ({cap(r['payer'])} {money(r['amount'])} {r['descr']}).\n{balance_text()}"
    await reply(update, msg)
    await notify(update, context, me, msg)


@member
async def delete(update, context, me):
    if not context.args or not context.args[0].lstrip("#").isdigit():
        await reply(update, "Usage: /delete 12")
        return
    await _delete(update, context, me, int(context.args[0].lstrip("#")))


@member
async def undo(update, context, me):
    rows = query("SELECT id FROM expenses ORDER BY id DESC LIMIT 1")
    if not rows:
        await reply(update, "Nothing to undo.")
        return
    await _delete(update, context, me, rows[0]["id"])


@member
async def settle(update, context, me):
    n = net_aaa()
    if n == 0:
        await reply(update, "Nothing to settle.")
        return
    debtor, creditor = ("bbb", "aaa") if n > 0 else ("aaa", "bbb")
    amount = abs(n)
    shares = {"aaa": 0, "bbb": 0}
    shares[creditor] = amount  # the payment is "for" the creditor
    insert(
        "INSERT INTO expenses(ts, payer, amount, share_aaa, share_bbb, descr, kind) "
        "VALUES (?,?,?,?,?,?,'settle')",
        (ts_of(update), debtor, amount, shares["aaa"], shares["bbb"], "settlement"),
    )
    msg = (
        f"Settled: {cap(debtor)} paid {cap(creditor)} {money(amount)}.\n"
        f"{balance_text()}{late_note(update)}"
    )
    await reply(update, msg)
    await notify(update, context, me, msg)


async def post_init(app: Application):
    await app.bot.set_my_commands(
        [
            BotCommand("add", "add an expense: /add 24.50 groceries"),
            BotCommand("balance", "who owes whom"),
            BotCommand("history", "last 10 entries"),
            BotCommand("edit", "edit an entry: /edit 3 +5"),
            BotCommand("undo", "delete last entry"),
            BotCommand("delete", "delete entry by number"),
            BotCommand("settle", "record the balance as paid"),
            BotCommand("help", "show help"),
        ]
    )


def main():
    init_db()
    app = Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(CommandHandler("iam", iam))
    app.add_handler(CommandHandler("add", add))
    app.add_handler(CommandHandler("edit", edit))
    app.add_handler(CommandHandler("balance", balance))
    app.add_handler(CommandHandler("history", history))
    app.add_handler(CommandHandler("delete", delete))
    app.add_handler(CommandHandler("undo", undo))
    app.add_handler(CommandHandler("settle", settle))
    # Telegram keeps messages sent while we were offline (up to 24h) and hands them
    # over on start, in order. Do not drop them.
    app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
