import os
import io
import csv
import time
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

BOT_TOKEN = os.getenv("BOT_TOKEN")

# 7 for weekly Bolt/Yango reports, or set to 1 in Render for daily reports
REPORT_DAYS = int(os.getenv("REPORT_DAYS", "7"))

# Free trial length in days before requiring payment
TRIAL_DAYS = int(os.getenv("TRIAL_DAYS", "7"))

# Comma-separated Park IDs of paying clients (set in Render -> Environment Variables)
APPROVED_USERS = {
    uid.strip()
    for uid in os.getenv("APPROVED_USERS", "").split(",")
    if uid.strip()
}

# Set your real card details in Render -> Environment Variables as PAYMENT_INFO
PAYMENT_INFO = os.getenv(
    "PAYMENT_INFO",
    "Kart (Bank adı): XXXX XXXX XXXX XXXX\nAd Soyad: A. Ə.",
)

# Set your real support contact in Render -> Environment Variables as SUPPORT_INFO
SUPPORT_INFO = os.getenv(
    "SUPPORT_INFO",
    "Telegram: @SizinUsername\nWhatsApp: +994 XX XXX XX XX\nİş saatları: 09:00 – 21:00",
)

USER_REPORTS = {}
TRIAL_START = {}  # Stores {chat_id: first_seen_timestamp}

COLUMN_ALIASES = {
    "driver": [
        "driver name", "driver", "sürücü", "surucu", "ad soyad", "name",
        "водитель", "фио", "full name",
    ],
    "hours": [
        "hours online", "online hours", "supply hours", "hours", "saat",
        "onlayn saat", "часы на линии", "время на линии", "online time",
    ],
    "trips": [
        "completed trips", "finished orders", "trips", "orders", "gediş",
        "gedis", "sifariş", "sifaris", "gediş sayı", "поездки", "заказы",
    ],
    "earnings": [
        "earnings (azn)", "gross earnings", "total earnings", "earnings",
        "revenue", "qazanc", "ümumi qazanc", "umumi qazanc", "доход",
        "заработок", "выручка", "amount",
    ],
}

SAMPLE_CSV = """Driver Name,Hours Online,Completed Trips,Earnings (AZN)
Ali Mammadov,52,118,540.50
Rashad Hasanov,48,34,155.00
Elvin Aliyev,56,132,615.80
Kamran Guliyev,45,29,138.40
Orxan Huseynov,50,105,495.20
Tural Jafarov,40,22,108.00
Nurlan Mustafayev,49,98,452.00
Vusal Bayramov,36,64,298.50
Samir Rzayev,44,31,149.20
Farid Ismayilov,54,124,582.10
"""

TUTORIAL_TEXT = (
    "📖 *FleetAZ — İstifadə Qaydası (Tutorial)*\n\n"
    "1️⃣ *Bolt və ya Yango-dan hesabatı yükləyin:*\n"
    "• *Bolt Fleet:* `Finances` → `Earnings per driver` → `Download CSV`\n"
    "• *Yango Fleet:* Hesabatlar bölməsindən sürücülər üzrə `.csv` faylını ixrac edin.\n\n"
    "2️⃣ *Faylı bura göndərin:*\n"
    "Yüklədiyiniz `.csv` faylını elə bu Telegram çatına sənəd (file) kimi göndərin.\n\n"
    "3️⃣ *Nəticələri oxuyun:*\n"
    "• *Bal (0–100):* Sürücünün saatlıq qazancı (60%) və gediş sürəti (40%) əsasında hesablanır.\n"
    "• *Günlük Qazanc/İtki:* Park ortalaması ilə müqayisədə sürücünün gündə nə qədər çox (`+AZN`) və ya az (`-AZN`) qazandırdığını göstərir.\n"
    "• *Düymələr:* Hesabatın altındakı düymələrlə ən yaxşı, ən zəif və tam siyahıya baxa bilərsiniz.\n\n"
    "💡 *Hələ faylınız yoxdur?* Aşağıdakı *Nümunə Fayl* düyməsini sıxın və gələn faylı bu çata geri göndərin!"
)


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"FleetAZ bot is running.")

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.getenv("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()


def has_access(chat_id: int) -> bool:
    if str(chat_id) in APPROVED_USERS:
        return True
    now = time.time()
    first_seen = TRIAL_START.setdefault(chat_id, now)
    days_used = (now - first_seen) / 86400
    return days_used <= TRIAL_DAYS


def clean_float(val) -> float:
    if val is None:
        return 0.0
    s = str(val).strip()
    for token in ("AZN", "azn", "₼", " "):
        s = s.replace(token, "")
    if "," in s and "." not in s:
        s = s.replace(",", ".")
    elif "," in s and "." in s:
        s = s.replace(",", "")
    try:
        return float(s)
    except ValueError:
        return 0.0


def match_columns(headers):
    mapped = {}
    lower_map = {h.strip().lower().lstrip("\ufeff"): h for h in headers if h}
    for key, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            if alias in lower_map:
                mapped[key] = lower_map[alias]
                break
        if key not in mapped:
            for col_lower, col_orig in lower_map.items():
                if any(alias in col_lower for alias in aliases):
                    mapped[key] = col_orig
                    break
    return mapped


def parse_csv_bytes(raw_bytes: bytes):
    text = raw_bytes.decode("utf-8-sig", errors="ignore")
    first_line = text.splitlines()[0] if text.splitlines() else ""
    delimiter = ";" if first_line.count(";") > first_line.count(",") else ","

    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    if not reader.fieldnames:
        return None, "Fayl boşdur və ya başlıqlar tapılmadı."

    col_map = match_columns(reader.fieldnames)
    missing = [k for k in ("driver", "hours", "trips", "earnings") if k not in col_map]
    if missing:
        cols_preview = ", ".join(h.strip() for h in reader.fieldnames if h)
        return None, (
            f"❌ Bəzi sütunlar tapılmadı: `{', '.join(missing)}`\n"
            f"Fayldakı sütunlar: `{cols_preview}`\n\n"
            "Kömək üçün `/help`, dəstək üçün `/support` və ya nümunə fayl üçün `/sample` yazın."
        )

    drivers = []
    for row in reader:
        name = (row.get(col_map["driver"]) or "").strip()
        hours = clean_float(row.get(col_map["hours"]))
        trips = int(clean_float(row.get(col_map["trips"])))
        earnings = clean_float(row.get(col_map["earnings"]))
        if not name or hours <= 0:
            continue
        drivers.append({
            "name": name,
            "hours": hours,
            "trips": trips,
            "earnings": earnings,
            "azn_hr": earnings / hours,
            "trips_hr": trips / hours,
            "daily_earn": earnings / REPORT_DAYS,
        })

    if not drivers:
        return None, "Faylda onlayn saatı 0-dan böyük olan sürücü tapılmadı."

    max_azn_hr = max(d["azn_hr"] for d in drivers) or 1.0
    max_trips_hr = max(d["trips_hr"] for d in drivers) or 1.0
    fleet_avg = sum(d["azn_hr"] for d in drivers) / len(drivers)

    for d in drivers:
        d["score"] = round(
            (d["azn_hr"] / max_azn_hr) * 60 + (d["trips_hr"] / max_trips_hr) * 40, 1
        )
        d["total_diff"] = round((d["azn_hr"] - fleet_avg) * d["hours"], 1)
        d["daily_diff"] = round(d["total_diff"] / REPORT_DAYS, 1)
        d["est_loss"] = round(max(0.0, -d["total_diff"]), 1)

        if d["azn_hr"] >= fleet_avg * 1.1:
            d["status"] = "🟢 Əla"
        elif d["azn_hr"] >= fleet_avg * 0.85:
            d["status"] = "🟡 Normal"
        else:
            d["status"] = "🔴 Zəif"

    drivers.sort(key=lambda x: x["score"], reverse=True)
    return {"drivers": drivers, "fleet_avg": fleet_avg}, None


def build_start_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("❓ Necə istifadə olunur?", callback_data="show_tutorial"),
        ],
        [
            InlineKeyboardButton("📂 Nümunə Fayl (Test)", callback_data="get_sample"),
            InlineKeyboardButton("💎 Tariflər", callback_data="show_pricing"),
        ],
        [
            InlineKeyboardButton("📞 Dəstək / Əlaqə", callback_data="show_support"),
        ],
    ])


def build_report_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🏆 Ən Yaxşılar (Best)", callback_data="show_top"),
            InlineKeyboardButton("⚠️ Ən Zəiflər (Worst)", callback_data="show_red"),
        ],
        [
            InlineKeyboardButton("📅 Günlük Qazanc / İtki", callback_data="show_daily"),
        ],
        [
            InlineKeyboardButton("📋 Tam Reytinq", callback_data="show_all"),
            InlineKeyboardButton("📞 Dəstək", callback_data="show_support"),
        ],
    ])


def get_support_text(chat_id: int) -> str:
    return (
        "📞 *FleetAZ — Dəstək və Əlaqə*\n\n"
        "Sualınız varsa, fayl oxunmursa və ya ödəniş çekini göndərmək istəyirsinizsə, "
        "bizimlə birbaşa əlaqə saxlayın:\n\n"
        f"{SUPPORT_INFO}\n\n"
        f"🆔 Sizin Park ID: `{chat_id}`\n"
        "_(Müraciət edərkən Park ID-ni qeyd etməyiniz xahiş olunur.)_"
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    TRIAL_START.setdefault(chat_id, time.time())
    await update.message.reply_text(
        "👋 *FleetAZ-a xoş gəlmisiniz!*\n\n"
        "Bolt və ya Yango sürücü hesabatını (`.csv` faylı) bura göndərin.\n"
        "Bot saniyələr içində göstərir:\n"
        "• 🏆 *Ən yaxşı* və ⚠️ *ən zəif* sürücü reytinqi\n"
        "• 📅 Hər sürücünün *günlük qazanc / itkisi* (AZN/gün)\n"
        "• 📊 *0–100 effektivlik balı*\n\n"
        f"🎁 İlk *{TRIAL_DAYS} gün pulsuz sınaq* aktivdir.\n"
        "Başlamaq üçün aşağıdakı düymələrdən birini sıxın:",
        parse_mode="Markdown",
        reply_markup=build_start_keyboard(),
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        TUTORIAL_TEXT,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📂 Nümunə Fayl (Test)", callback_data="get_sample")],
            [InlineKeyboardButton("📞 Dəstək / Əlaqə", callback_data="show_support")],
        ]),
    )


async def support_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    await update.message.reply_text(
        get_support_text(chat_id),
        parse_mode="Markdown",
    )


async def pricing(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    await update.message.reply_text(
        "💎 *FleetAZ Tarif Planları*\n\n"
        f"• *Sınaq (Trial):* {TRIAL_DAYS} gün PULSUZ\n"
        "• *Start (30 maşına qədər):* *50 AZN / ay*\n"
        "• *Park Pro (31–100 maşın):* *90 AZN / ay*\n"
        "• *Enterprise (100+ maşın):* *150+ AZN / ay*\n\n"
        f"💳 *Ödəniş üsulu (Kartdan-karta):*\n`{PAYMENT_INFO}`\n\n"
        f"🆔 Sizin Park ID: `{chat_id}`\n"
        "Ödəniş etdikdən sonra çeki və Park ID-ni bizə göndərin, dərhal aktiv edək.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📞 Dəstək / Çek göndər", callback_data="show_support")]
        ]),
    )


async def send_sample(update: Update, context: ContextTypes.DEFAULT_TYPE):
    buf = io.BytesIO(SAMPLE_CSV.encode("utf-8"))
    buf.name = "sample_drivers.csv"
    await update.message.reply_document(
        document=buf,
        filename="sample_drivers.csv",
        caption="Test üçün nümunə fayl (7 günlük). Bunu elə bu çata geri göndərin!",
    )


async def handle_csv(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not has_access(chat_id):
        await update.message.reply_text(
            f"⏳ *{TRIAL_DAYS} günlük pulsuz sınaq müddətiniz başa çatıb.*\n\n"
            "Botdan istifadəyə davam etmək üçün ödəniş edin və çeki bizə göndərin:\n\n"
            f"💳 *Ödəniş üsulu (Kartdan-karta):*\n`{PAYMENT_INFO}`\n\n"
            f"🆔 Sizin Park ID: `{chat_id}`",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("💎 Tariflər", callback_data="show_pricing")],
                [InlineKeyboardButton("📞 Dəstək / Çek göndər", callback_data="show_support")],
            ]),
        )
        return

    doc = update.message.document
    if not doc or not doc.file_name.lower().endswith(".csv"):
        await update.message.reply_text(
            "Zəhmət olmasa yalnız `.csv` faylı göndərin.\nKömək üçün `/help` və ya test üçün `/sample` yazın.",
            parse_mode="Markdown",
        )
        return

    file = await doc.get_file()
    raw_bytes = bytes(await file.download_as_bytearray())
    result, error = parse_csv_bytes(raw_bytes)

    if error:
        await update.message.reply_text(error, parse_mode="Markdown")
        return

    USER_REPORTS[chat_id] = result

    drivers = result["drivers"]
    fleet_avg = result["fleet_avg"]
    total_earn = sum(d["earnings"] for d in drivers)
    total_loss = sum(d["est_loss"] for d in drivers)
    daily_loss = total_loss / REPORT_DAYS
    red_count = sum(1 for d in drivers if d["status"] == "🔴 Zəif")
    top_d = drivers[0]
    worst_d = min(drivers, key=lambda x: x["daily_diff"])

    summary = (
        f"📊 *FleetAZ Park Analizi ({len(drivers)} sürücü)*\n"
        f"_(Hesabat dövrü: {REPORT_DAYS} gün)_\n\n"
        f"💰 Ümumi qazanc: *{total_earn:,.0f} AZN*\n"
        f"⚖️ Park ortalaması: *{fleet_avg:.2f} AZN/saat*\n"
        f"🔴 Zəif / riskli sürücü: *{red_count} nəfər*\n"
        f"💸 Parkın gündəlik itkisi: *~{daily_loss:,.1f} AZN/gün* (*~{total_loss:,.0f} AZN* cəmi)\n\n"
        f"🏆 *#1 Ən yaxşı:* {top_d['name']} (`+{top_d['daily_diff']:.1f} AZN/gün`)\n"
        f"⚠️ *Ən zəif:* {worst_d['name']} (`{worst_d['daily_diff']:.1f} AZN/gün`)\n\n"
        "Detallı reytinq və günlük qazanc/itki üçün düymələri sıxın:"
    )
    await update.message.reply_text(
        summary, parse_mode="Markdown", reply_markup=build_report_keyboard()
    )


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    chat_id = update.effective_chat.id

    if query.data == "show_tutorial":
        await query.message.reply_text(
            TUTORIAL_TEXT,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📂 Nümunə Fayl (Test)", callback_data="get_sample")],
                [InlineKeyboardButton("📞 Dəstək / Əlaqə", callback_data="show_support")],
            ]),
        )
        return

    if query.data == "show_support":
        await query.message.reply_text(
            get_support_text(chat_id),
            parse_mode="Markdown",
        )
        return

    if query.data == "get_sample":
        buf = io.BytesIO(SAMPLE_CSV.encode("utf-8"))
        buf.name = "sample_drivers.csv"
        await query.message.reply_document(
            document=buf,
            filename="sample_drivers.csv",
            caption="Test üçün nümunə fayl (7 günlük). Bunu elə bu çata geri göndərin!",
        )
        return

    if query.data == "show_pricing":
        await query.message.reply_text(
            "💎 *FleetAZ Tarif Planları*\n\n"
            f"• *Sınaq (Trial):* {TRIAL_DAYS} gün PULSUZ\n"
            "• *Start (30 maşına qədər):* *50 AZN / ay*\n"
            "• *Park Pro (31–100 maşın):* *90 AZN / ay*\n"
            "• *Enterprise (100+ maşın):* *150+ AZN / ay*\n\n"
            f"💳 *Ödəniş üsulu (Kartdan-karta):*\n`{PAYMENT_INFO}`\n\n"
            f"🆔 Sizin Park ID: `{chat_id}`\n"
            "Ödəniş etdikdən sonra çeki və Park ID-ni bizə göndərin, dərhal aktiv edək.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📞 Dəstək / Çek göndər", callback_data="show_support")]
            ]),
        )
        return

    result = USER_REPORTS.get(chat_id)
    if not result:
        await query.message.reply_text(
            "Hesabat tapılmadı. Zəhmət olmasa `.csv` faylını yenidən göndərin.",
            parse_mode="Markdown",
        )
        return

    drivers = result["drivers"]

    if query.data == "show_top":
        lines = ["🏆 *Ən Yaxşı Sürücülər (Best Ranking):*\n"]
        for i, d in enumerate(drivers[:5], 1):
            sign = "+" if d["daily_diff"] >= 0 else ""
            lines.append(
                f"{i}. *{d['name']}* — Bal: `{d['score']}/100`\n"
                f"   Gündəlik fərq: *{sign}{d['daily_diff']:.1f} AZN/gün* | `{d['azn_hr']:.2f} AZN/s`"
            )
        await query.message.reply_text("\n".join(lines), parse_mode="Markdown")

    elif query.data == "show_red":
        worst = sorted(drivers, key=lambda x: x["daily_diff"])[:5]
        lines = ["⚠️ *Ən Zəif Sürücülər (Worst Ranking):*\n"]
        for i, d in enumerate(worst, 1):
            sign = "+" if d["daily_diff"] >= 0 else ""
            lines.append(
                f"{i}. *{d['name']}* — Bal: `{d['score']}/100`\n"
                f"   Gündəlik fərq: *{sign}{d['daily_diff']:.1f} AZN/gün* | Cəmi: *{sign}{d['total_diff']:.0f} AZN*"
            )
        await query.message.reply_text("\n".join(lines), parse_mode="Markdown")

    elif query.data == "show_daily":
        sorted_daily = sorted(drivers, key=lambda x: x["daily_diff"], reverse=True)
        lines = [f"📅 *Günlük Qazanc / İtki ({REPORT_DAYS} günlük orta):*\n"]
        for d in sorted_daily[:35]:
            sign = "+" if d["daily_diff"] >= 0 else ""
            icon = "🟢" if d["daily_diff"] > 0 else "🔴"
            lines.append(
                f"{icon} *{d['name']}*: *{sign}{d['daily_diff']:.1f} AZN/gün* "
                f"_(gündə {d['daily_earn']:.0f} AZN qazanc)_"
            )
        await query.message.reply_text("\n".join(lines), parse_mode="Markdown")

    elif query.data == "show_all":
        lines = ["📋 *Tam Sürücü Reytinqi (Bala görə):*\n"]
        for i, d in enumerate(drivers[:40], 1):
            sign = "+" if d["daily_diff"] >= 0 else ""
            lines.append(
                f"{i}. {d['status']} *{d['name']}* — `{d['score']}` bal | `{sign}{d['daily_diff']:.1f} AZN/gün`"
            )
        await query.message.reply_text("\n".join(lines), parse_mode="Markdown")


def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is missing!")

    threading.Thread(target=start_health_server, daemon=True).start()

    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("support", support_command))
    app.add_handler(CommandHandler("sample", send_sample))
    app.add_handler(CommandHandler("pricing", pricing))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_csv))
    app.add_handler(CallbackQueryHandler(button_handler))

    print("FleetAZ bot started...")
    app.run_polling()


if __name__ == "__main__":
    main()
