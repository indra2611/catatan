#!/usr/bin/env python3
from __future__ import annotations

import asyncio
import csv
import io
import os
import re
import textwrap
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple, List, Dict

import aiosqlite
from dateutil.relativedelta import relativedelta
from telegram import (
    Update,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    InputFile,
)
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# ==== CONFIG ====
DB_PATH = os.getenv("EXPENSE_DB", "expenses.db")
DEFAULT_CURRENCY = "Rp"
TZ = timezone(timedelta(hours=7))  # Asia/Jakarta

ADD_PLAIN_RE = re.compile(r"^\s*([^\d\n]+?)\s+(\d+[\d.,]*)\s*(.*)$")

# ==== DATA ====
@dataclass
class Expense:
    id: Optional[int]
    user_id: int
    chat_id: int
    item: str
    price: float
    qty_note: str
    currency: str
    ts: datetime

# ==== DB LAYER ====
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS expenses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    item TEXT NOT NULL,
    price REAL NOT NULL,
    qty_note TEXT DEFAULT '',
    currency TEXT DEFAULT 'Rp',
    ts TIMESTAMP NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_expenses_user_ts ON expenses(user_id, ts);
CREATE INDEX IF NOT EXISTS idx_expenses_item ON expenses(item);

CREATE TABLE IF NOT EXISTS settings (
    user_id INTEGER PRIMARY KEY,
    currency TEXT DEFAULT 'Rp'
);
"""

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(SCHEMA_SQL)
        await db.commit()

async def get_currency(user_id: int) -> str:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT currency FROM settings WHERE user_id=?", (user_id,)) as cur:
            row = await cur.fetchone()
            return row[0] if row else DEFAULT_CURRENCY

async def set_currency(user_id: int, currency: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO settings(user_id, currency) VALUES(?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET currency=excluded.currency",
            (user_id, currency),
        )
        await db.commit()

async def add_expense(e: Expense) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO expenses(user_id, chat_id, item, price, qty_note, currency, ts) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (e.user_id, e.chat_id, e.item, e.price, e.qty_note, e.currency, e.ts),
        )
        await db.commit()
        return cur.lastrowid

async def delete_expense(expense_id: int, user_id: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "DELETE FROM expenses WHERE id=? AND user_id=?", (expense_id, user_id)
        )
        await db.commit()
        return cur.rowcount

async def undo_last(user_id: int, chat_id: int) -> Optional[Expense]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT id, user_id, chat_id, item, price, qty_note, currency, ts "
            "FROM expenses WHERE user_id=? AND chat_id=? ORDER BY id DESC LIMIT 1",
            (user_id, chat_id),
        ) as cur:
            row = await cur.fetchone()
            if not row:
                return None
            await db.execute("DELETE FROM expenses WHERE id=?", (row[0],))
            await db.commit()
            return Expense(
                id=row[0],
                user_id=row[1],
                chat_id=row[2],
                item=row[3],
                price=row[4],
                qty_note=row[5],
                currency=row[6],
                ts=datetime.fromisoformat(row[7]) if isinstance(row[7], str) else row[7],
            )

async def fetch_expenses(user_id: int, start: datetime, end: datetime, item: Optional[str] = None) -> List[Expense]:
    q = (
        "SELECT id, user_id, chat_id, item, price, qty_note, currency, ts "
        "FROM expenses WHERE user_id=? AND ts BETWEEN ? AND ?"
    )
    args: List = [user_id, start, end]
    if item:
        q += " AND LOWER(item)=LOWER(?)"
        args.append(item)
    q += " ORDER BY ts ASC"
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(q, args) as cur:
            rows = await cur.fetchall()
            res: List[Expense] = []
            for r in rows:
                res.append(
                    Expense(
                        id=r[0], user_id=r[1], chat_id=r[2], item=r[3], price=r[4], qty_note=r[5], currency=r[6],
                        ts=datetime.fromisoformat(r[7]) if isinstance(r[7], str) else r[7],
                    )
                )
            return res

# ==== UTIL ====
def start_of_day(dt: datetime) -> datetime:
    return datetime(dt.year, dt.month, dt.day, tzinfo=TZ)

def end_of_day(dt: datetime) -> datetime:
    sod = start_of_day(dt)
    return sod + timedelta(days=1) - timedelta(microseconds=1)

def start_of_week(dt: datetime) -> datetime:
    return start_of_day(dt - timedelta(days=dt.weekday()))

def end_of_week(dt: datetime) -> datetime:
    return start_of_week(dt) + timedelta(days=7) - timedelta(microseconds=1)

def start_of_month(dt: datetime) -> datetime:
    return datetime(dt.year, dt.month, 1, tzinfo=TZ)

def end_of_month(dt: datetime) -> datetime:
    return start_of_month(dt) + relativedelta(months=1) - timedelta(microseconds=1)

def fmt_currency(val: float, symbol: str) -> str:
    s = f"{int(round(val)):,}".replace(",", ".")
    return f"{symbol}{s}"

def summarize(expenses: List[Expense], symbol: str) -> str:
    if not expenses:
        return "Tidak ada data."
    total = sum(e.price for e in expenses)
    by_item: Dict[str, float] = {}
    for e in expenses:
        by_item[e.item.lower()] = by_item.get(e.item.lower(), 0) + e.price
    lines = [f"Total: {fmt_currency(total, symbol)}", "Top item:"]
    for name, amt in sorted(by_item.items(), key=lambda x: x[1], reverse=True)[:10]:
        lines.append(f"• {name}: {fmt_currency(amt, symbol)}")
    return "\n".join(lines)

def parse_add_args(text: str) -> Optional[Tuple[str, float, str]]:
    txt = text.strip()
    if txt.startswith("/add"):
        parts = txt.split(maxsplit=1)
        if len(parts) == 1:
            return None
        txt = parts[1]
    m = ADD_PLAIN_RE.match(txt)
    if not m:
        return None
    item = m.group(1).strip()
    price_str = m.group(2).replace(".", "").replace(",", "")
    try:
        price = float(price_str)
    except ValueError:
        return None
    note = m.group(3).strip()
    return item, price, note

def parse_period(args: List[str], now: datetime) -> Optional[Tuple[datetime, datetime]]:
    if not args:
        return None
    key = args[0].lower()
    if key in ("daily", "harian", "today"):
        return start_of_day(now), end_of_day(now)
    if key in ("weekly", "mingguan"):
        return start_of_week(now), end_of_week(now)
    if key in ("monthly", "bulanan"):
        return start_of_month(now), end_of_month(now)
    if key == "range" and len(args) >= 3:
        try:
            start = datetime.fromisoformat(args[1]).replace(tzinfo=TZ)
            end = datetime.fromisoformat(args[2]).replace(tzinfo=TZ) + timedelta(days=1) - timedelta(microseconds=1)
            return start, end
        except Exception:
            return None
    return None

# ==== HANDLERS ====
HELP_TEXT = textwrap.dedent("""
    Cara pakai:
    1) Tambah pengeluaran
       • /add <item> <harga> [qty/note]
         contoh: /add ayam 45000 2kg
       • atau cukup kirim: ayam 45000 2kg

    2) Laporan ringkas
       • /report → pilih Today / Week / Month
       • /report daily|weekly|monthly [item]
       • /report range YYYY-MM-DD YYYY-MM-DD [item]

    3) Top pengeluaran per item
       • /top daily|weekly|monthly [limit]

    4) Export CSV
       • /export [daily|weekly|monthly]
       • /export range YYYY-MM-DD YYYY-MM-DD

    5) Lainnya
       • /undo → batalkan input terakhir
       • /delete <id> → hapus berdasarkan ID
       • /currency <symbol> → set simbol mata uang (default: Rp)

    Tips: untuk filter item tertentu, tambahkan nama item di akhir perintah /report.
    Contoh: /report monthly ayam
""")

def quick_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("Today", callback_data="report:daily"),
        InlineKeyboardButton("Week", callback_data="report:weekly"),
        InlineKeyboardButton("Month", callback_data="report:monthly"),
    ]])

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await init_db()
    user = update.effective_user
    symbol = await get_currency(user.id)
    text = "Halo! Saya bot pencatat pengeluaran.\n\n" + HELP_TEXT + f"\nMata uang saat ini: {symbol}"
    await update.message.reply_text(text)

async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP_TEXT)

async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await init_db()
    args = parse_add_args(update.message.text)
    if not args:
        await update.message.reply_text("Format salah. Contoh: /add ayam 45000 2kg atau kirim: ayam 45000 2kg")
        return
    item, price, note = args
    user = update.effective_user
    symbol = await get_currency(user.id)
    e = Expense(None, user.id, update.effective_chat.id, item, price, note, symbol, datetime.now(TZ))
    eid = await add_expense(e)
    await update.message.reply_text(f"✅ Tercatat #{eid}: {item} {fmt_currency(price, symbol)} {('('+note+')') if note else ''}")

async def msg_plain_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = parse_add_args(update.message.text)
    if not args:
        return
    update.message.text = f"/add {update.message.text.strip()}"
    await cmd_add(update, context)

async def cmd_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await init_db()
    now = datetime.now(TZ)
    args = context.args
    item_filter: Optional[str] = None

    if args and args[-1] not in ("daily", "weekly", "monthly", "range"):
        period = parse_period(args[:-1], now)
        if period:
            item_filter = args[-1]
        else:
            period = parse_period(args, now)
    else:
        period = parse_period(args, now)

    if not period:
        await update.message.reply_text("Pilih periode:", reply_markup=quick_keyboard())
        return

    start, end = period
    user = update.effective_user
    symbol = await get_currency(user.id)
    rows = await fetch_expenses(user.id, start, end, item_filter)
    title = f"Laporan {start.date()} s/d {end.date()}" + (f" — item: {item_filter}" if item_filter else "")
    body = summarize(rows, symbol)

    detail_lines = []
    for e in rows[-10:]:
        ts = e.ts.astimezone(TZ).strftime("%d/%m %H:%M")
        detail_lines.append(f"#{e.id} {ts} • {e.item} {fmt_currency(e.price, symbol)} {('('+e.qty_note+')') if e.qty_note else ''}")

    text = title + "\n" + body
    if detail_lines:
        text += "\n\nTerakhir:\n" + "\n".join(detail_lines)
    await update.message.reply_text(text)

async def cb_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    _, key = query.data.split(":", 1)
    now = datetime.now(TZ)
    if key == "daily":
        period = (start_of_day(now), end_of_day(now))
    elif key == "weekly":
        period = (start_of_week(now), end_of_week(now))
    else:
        period = (start_of_month(now), end_of_month(now))

    user = query.from_user
    symbol = await get_currency(user.id)
    rows = await fetch_expenses(user.id, *period)
    title = f"Laporan {period[0].date()} s/d {period[1].date()}"
    body = summarize(rows, symbol)
    await query.edit_message_text(title + "\n" + body)

async def cmd_top(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await init_db()
    now = datetime.now(TZ)
    args = context.args
    if not args:
        await update.message.reply_text("Format: /top daily|weekly|monthly [limit]")
        return
    period = parse_period([args[0]], now)
    if not period:
        await update.message.reply_text("Gunakan: /top daily|weekly|monthly")
        return
    limit = 10
    if len(args) >= 2:
        try:
            limit = max(1, min(50, int(args[1])))
        except Exception:
            pass

    start, end = period
    user = update.effective_user
    symbol = await get_currency(user.id)
    rows = await fetch_expenses(user.id, start, end)
    agg: Dict[str, float] = {}
    for e in rows:
        agg[e.item.lower()] = agg.get(e.item.lower(), 0) + e.price
    top = sorted(agg.items(), key=lambda x: x[1], reverse=True)[:limit]
    if not top:
        await update.message.reply_text("Tidak ada data.")
        return
    lines = [f"Top {limit} item {start.date()}—{end.date()}"]
    for name, amt in top:
        lines.append(f"• {name}: {fmt_currency(amt, symbol)}")
    await update.message.reply_text("\n".join(lines))

async def cmd_export(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await init_db()
    now = datetime.now(TZ)
    args = context.args
    period = parse_period(args or ["monthly"], now)
    if not period:
        await update.message.reply_text("Format: /export [daily|weekly|monthly] atau /export range YYYY-MM-DD YYYY-MM-DD")
        return
    start, end = period
    user = update.effective_user
    symbol = await get_currency(user.id)
    rows = await fetch_expenses(user.id, start, end)

    if not rows:
        await update.message.reply_text("Tidak ada data untuk diexport.")
        return

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["id", "timestamp", "item", "price", "note", "currency"])
    for e in rows:
        writer.writerow([
            e.id,
            e.ts.astimezone(TZ).isoformat(timespec="seconds"),
            e.item,
            int(round(e.price)),
            e.qty_note,
            e.currency or symbol,
        ])
    output.seek(0)

    filename = f"expenses_{start.date()}_{end.date()}.csv"
    await update.message.reply_document(
        document=InputFile(io.BytesIO(output.getvalue().encode("utf-8")), filename=filename),
        caption=f"Export {start.date()} s/d {end.date()}"
    )

async def cmd_currency(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await init_db()
    if not context.args:
        symbol = await get_currency(update.effective_user.id)
        await update.message.reply_text(f"Mata uang saat ini: {symbol}")
        return
    symbol = context.args[0]
    await set_currency(update.effective_user.id, symbol)
    await update.message.reply_text(f"✅ Mata uang di-set ke: {symbol}")

async def cmd_delete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await init_db()
    if not context.args:
        await update.message.reply_text("Format: /delete <id>")
        return
    try:
        eid = int(context.args[0])
    except Exception:
        await update.message.reply_text("ID tidak valid.")
        return
    n = await delete_expense(eid, update.effective_user.id)
    if n:
        await update.message.reply_text(f"✅ Dihapus #{eid}")
    else:
        await update.message.reply_text("Data tidak ditemukan / bukan milik Anda.")

async def cmd_undo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await init_db()
    row = await undo_last(update.effective_user.id, update.effective_chat.id)
    if not row:
        await update.message.reply_text("Tidak ada yang bisa dibatalkan.")
        return
    symbol = await get_currency(update.effective_user.id)
    await update.message.reply_text(f"↩️ Batal #{row.id}: {row.item} {fmt_currency(row.price, symbol)}")

async def unknown(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Maaf, perintah tidak dikenali. Ketik /help untuk bantuan.")

async def main():
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN environment variable is required")

    await init_db()

    app = (
        ApplicationBuilder()
        .token(token)
        .concurrent_updates(True)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("report", cmd_report))
    app.add_handler(CommandHandler("top", cmd_top))
    app.add_handler(CommandHandler("export", cmd_export))
    app.add_handler(CommandHandler("currency", cmd_currency))
    app.add_handler(CommandHandler("delete", cmd_delete))
    app.add_handler(CommandHandler("undo", cmd_undo))

    app.add_handler(CallbackQueryHandler(cb_report, pattern=r"^report:"))

    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, msg_plain_add))
    app.add_handler(MessageHandler(filters.COMMAND, unknown))

    print("Bot is running… Press Ctrl+C to stop.")
    await app.run_polling(close_loop=False)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
