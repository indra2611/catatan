# Telegram Expense Bot (Render-ready)

Bot Telegram untuk mencatat pengeluaran: input cepat, laporan harian/mingguan/bulanan, filter per item, export CSV. DB: SQLite (`expenses.db`).

## Jalankan lokal (opsional)
```bash
pip install -r requirements.txt
export TELEGRAM_BOT_TOKEN=xxxxxxxx
python telegram_expense_bot.py
```

## Deploy gratis di Render (24/7)
1. Commit semua file ini ke repo GitHub.
2. Masuk https://render.com → **New +** → **Background Worker**.
3. Pilih repo ini.
4. **Build Command**: `pip install -r requirements.txt`
5. **Start Command**: `python telegram_expense_bot.py`
6. **Environment** → tambahkan `TELEGRAM_BOT_TOKEN`.
7. Deploy → status **Running** → bot aktif.
