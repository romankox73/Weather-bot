import os
import re
import csv
import html
import telebot
import requests
import psycopg2
from contextlib import contextmanager
from datetime import date, timedelta
from urllib.parse import quote
from psycopg2.extras import RealDictCursor
from psycopg2.pool import ThreadedConnectionPool
from telebot import types
from flask import Flask, request

# ───────────────────────── Настройки ─────────────────────────
BOT_TOKEN = os.environ.get("TELEGRAM_TOKEN")
APIFY_TOKEN = os.environ.get("APIFY_TOKEN", "")
DATABASE_URL = os.environ.get("DATABASE_URL", "")
if not BOT_TOKEN:
    try:
        from config import BOT_TOKEN as CFG_TOKEN
        BOT_TOKEN = CFG_TOKEN
    except ImportError:
        raise ValueError("Нет ни TELEGRAM_TOKEN, ни config.py")

# Разрешённые Telegram ID. Впиши сюда 3 ID ИЛИ задай переменную ALLOWED_IDS="1,2,3" на Render.
DEFAULT_ALLOWED_IDS = [
    840970840,    # я
    1069963014,   # коллега 1
    7527393497,   # коллега 2
]
_env_ids = os.environ.get("ALLOWED_IDS", "")
ALLOWED_IDS = set(DEFAULT_ALLOWED_IDS) | {
    int(x) for x in _env_ids.replace(" ", "").split(",") if x.strip().isdigit()
}
if not ALLOWED_IDS:
    print("[!] ALLOWED_IDS пуст: бот никого не пустит. Узнай ID командой /myid")

WEBHOOK_BASE = os.environ.get("RENDER_EXTERNAL_URL", "https://weather-bot-0v1m.onrender.com").rstrip("/")
WEBHOOK_URL = f"{WEBHOOK_BASE}/{BOT_TOKEN}"

bot = telebot.TeleBot(BOT_TOKEN)
app = Flask(__name__)

esc = html.escape

STATUS_LABELS = {
    "not_called": "⚪ Не звонили",
    "called": "📞 Дозвонились",
    "kp_sent": "📨 КП отправлено",
    "thinking": "🤔 Думает",
    "client": "✅ Клиент",
    "refused": "❌ Отказ",
    "skipped": "⏭ Пропущен",
    "not_target": "🚫 Нецелевая",
}
STATUS_EMOJI = {
    "not_called": "⚪", "called": "📞", "kp_sent": "📨",
    "thinking": "🤔", "client": "✅", "refused": "❌", "skipped": "⏭", "not_target": "🚫",
}
RELEVANCE_LABEL = {"A": "⭐", "B": "○", "C": "·"}
PER_PAGE = 5
CITIES_PER_PAGE = 30

# Чаты, ожидающие ввод города для погоды
WEATHER_WAIT = set()
# Ожидание текста заметки: chat_id -> ("crm", cid) | ("comp", city_idx, page, cid)
NOTE_WAIT = {}
# Ожидание даты перезвона: chat_id -> cid
CB_WAIT = {}
# Фильтр очереди CRM (приоритет и город)
CRM_FILTER = {"prio": 0, "city": ""}
# Раздел «Буровые»: показывать только кандидатов ТБСУ
BUR_ONLY_CAND = False

# ───────────────────────── База данных ─────────────────────────
_pool = None


def get_pool():
    global _pool
    if _pool is None:
        _pool = ThreadedConnectionPool(1, 5, DATABASE_URL, sslmode="require")
    return _pool


@contextmanager
def db(dict_cursor=False):
    pool = get_pool()
    conn = pool.getconn()
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor) if dict_cursor else conn.cursor()
        try:
            yield cur
        finally:
            cur.close()
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        pool.putconn(conn)


def init_db():
    with db() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS clients (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                phone TEXT,
                email TEXT,
                city TEXT,
                relevance TEXT,
                status TEXT DEFAULT 'not_called',
                note TEXT DEFAULT '',
                updated_at TIMESTAMP DEFAULT NOW()
            );
        """)
        ensure_columns(cur)
        cur.execute("UPDATE clients SET city = regexp_replace(TRIM(city), '\\s+', ' ', 'g') WHERE city IS NOT NULL AND city <> '';")
        sync_csv_to_db(cur)
        import_candidates(cur)


def ensure_columns(cur):
    """Добавляет колонки для слоя кандидатов ТБСУ (идемпотентно)."""
    cur.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS priority INTEGER;")
    cur.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS grp TEXT DEFAULT '';")
    cur.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS address TEXT DEFAULT '';")
    cur.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS website TEXT DEFAULT '';")
    cur.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS map_url TEXT DEFAULT '';")
    cur.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS categories TEXT DEFAULT '';")
    cur.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS reason TEXT DEFAULT '';")
    cur.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS contact_score INTEGER;")
    cur.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS callback_at TIMESTAMP;")


def _norm_key(s):
    s = (s or "").lower().replace("ё", "е")
    for ch in '«»"\'':
        s = s.replace(ch, "")
    for ch in ".,()/-":
        s = s.replace(ch, " ")
    return " ".join(s.split())


def import_candidates(cur):
    """Импорт кандидатов ТБСУ (TBSU_kandidaty.csv): отдельный слой очереди.
    Существующие компании, статусы и заметки не сбрасываются."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "TBSU_kandidaty.csv")
    if not os.path.exists(path):
        return
    cur.execute("SELECT id, name, COALESCE(city, '') FROM clients;")
    by_key = {}
    for cid, name, city in cur.fetchall():
        by_key.setdefault((_norm_key(name), _norm_key(city)), []).append(cid)
    added, updated = 0, 0
    with open(path, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            name = (row.get("name") or "").strip()
            if not name:
                continue
            city = (row.get("city") or "").strip()
            phone = (row.get("phone") or "").strip()
            email = (row.get("email") or "").strip()
            address = (row.get("address") or "").strip()
            website = (row.get("website") or "").strip()
            map_url = (row.get("2gis_url") or "").strip()
            categories = (row.get("categories") or "").strip()
            reason = (row.get("reason") or "").strip()
            grp = (row.get("group") or "").strip()
            try:
                priority = int(str(row.get("priority") or "").strip() or 0) or None
            except ValueError:
                priority = None
            try:
                cscore = int(str(row.get("contact_score") or "").strip() or 0)
                cscore = cscore if cscore > 0 else None
            except ValueError:
                cscore = None
            ids = by_key.get((_norm_key(name), _norm_key(city))) or []
            if ids:
                for cid in ids:
                    cur.execute(
                        "UPDATE clients SET priority = %s, grp = %s, address = %s, website = %s, "
                        "map_url = %s, categories = %s, reason = %s, contact_score = %s, "
                        "phone = COALESCE(NULLIF(phone, ''), %s), "
                        "email = COALESCE(NULLIF(email, ''), %s) "
                        "WHERE id = %s;",
                        (priority, grp, address, website, map_url, categories, reason, cscore,
                         phone, email, cid),
                    )
                    updated += 1
            else:
                cur.execute(
                    "INSERT INTO clients (name, phone, email, city, priority, grp, address, website, "
                    "map_url, categories, reason, contact_score) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);",
                    (name, phone, email, city, priority, grp, address, website, map_url,
                     categories, reason, cscore),
                )
                added += 1
    print(f"[i] Кандидаты ТБСУ: обновлено {updated}, добавлено {added}")


def sync_csv_to_db(cur):
    """Добавляет в БД только новые компании из CSV (существующие и их статусы не трогает)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "all_cities.csv")
    if not os.path.exists(path):
        return
    cur.execute("SELECT name, COALESCE(city, ''), COALESCE(phone, '') FROM clients;")
    existing = {(r[0], r[1], r[2]) for r in cur.fetchall()}
    added = 0
    with open(path, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            name = (row.get("name") or "Без названия").strip()
            phone = (row.get("allPhones") or row.get("phone") or "").strip()
            email = (row.get("email") or "").strip()
            city = (row.get("searchCity") or row.get("city") or "").strip()
            relevance = (row.get("relevance") or "").strip().upper()
            key = (name, city, phone)
            if key in existing:
                continue
            existing.add(key)
            cur.execute(
                "INSERT INTO clients (name, phone, email, city, relevance) VALUES (%s, %s, %s, %s, %s)",
                (name, phone, email, city, relevance),
            )
            added += 1
    if added:
        print(f"[i] Добавлено новых компаний из CSV: {added}")


def mark_not_target(cur):
    """Помечает нецелевые из not_target.csv (только not_called)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "not_target.csv")
    if not os.path.exists(path):
        return
    marked = 0
    with open(path, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            name = (row.get("name") or "").strip()
            if not name:
                continue
            phone = (row.get("allPhones") or row.get("phone") or "").strip()
            city = (row.get("searchCity") or row.get("city") or "").strip()
            cur.execute(
                "UPDATE clients SET status = 'not_target', updated_at = NOW() "
                "WHERE name = %s AND COALESCE(city, '') = %s AND COALESCE(phone, '') = %s "
                "AND status = 'not_called';",
                (name, city, phone),
            )
            marked += cur.rowcount
    if marked:
        print(f"[i] Помечено нецелевых: {marked}")


def mark_check(cur):
    """Ставит заметку проверить для компаний из check.csv (статус не меняем)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "check.csv")
    if not os.path.exists(path):
        return
    marked = 0
    with open(path, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            name = (row.get("name") or "").strip()
            if not name:
                continue
            phone = (row.get("allPhones") or row.get("phone") or "").strip()
            city = (row.get("searchCity") or row.get("city") or "").strip()
            cur.execute(
                "UPDATE clients SET note = 'проверить', updated_at = NOW() "
                "WHERE name = %s AND COALESCE(city, '') = %s AND COALESCE(phone, '') = %s "
                "AND status = 'not_called' AND COALESCE(note, '') = '';",
                (name, city, phone),
            )
            marked += cur.rowcount
    if marked:
        print(f"[i] Помечено проверить: {marked}")


REL_ORDER_SQL = "CASE relevance WHEN 'A' THEN 1 WHEN 'B' THEN 2 WHEN 'C' THEN 3 ELSE 4 END"


def get_stats():
    with db() as cur:
        cur.execute("SELECT status, COUNT(*) FROM clients GROUP BY status;")
        stats = {r[0]: r[1] for r in cur.fetchall()}
        cur.execute("SELECT COUNT(*) FROM clients;")
        return cur.fetchone()[0], stats


def _queue_where(status, prio=None, city=None):
    sql = "status = %s AND priority IS NOT NULL"
    params = [status]
    if prio:
        sql += " AND priority = %s"
        params.append(prio)
    if city:
        sql += " AND city = %s"
        params.append(city)
    return sql, params


def get_next_client(status="not_called", prio=None, city=None):
    where, params = _queue_where(status, prio, city)
    with db(True) as cur:
        cur.execute(
            f"SELECT * FROM clients WHERE {where} "
            "ORDER BY priority, contact_score DESC NULLS LAST, id LIMIT 1;",
            tuple(params),
        )
        return cur.fetchone()


def count_status(status):
    with db() as cur:
        cur.execute("SELECT COUNT(*) FROM clients WHERE status = %s;", (status,))
        return cur.fetchone()[0]


def count_queue(status, prio=None, city=None):
    where, params = _queue_where(status, prio, city)
    with db() as cur:
        cur.execute(f"SELECT COUNT(*) FROM clients WHERE {where};", tuple(params))
        return cur.fetchone()[0]


def set_status(client_id, status):
    if status not in STATUS_LABELS:
        return
    with db() as cur:
        cur.execute(
            "UPDATE clients SET status = %s, updated_at = NOW() WHERE id = %s;",
            (status, client_id),
        )


def set_note(cid, note):
    with db() as cur:
        cur.execute("UPDATE clients SET note = %s, updated_at = NOW() WHERE id = %s;", (note, cid))


def set_callback_at(cid, dt):
    with db() as cur:
        cur.execute(
            "UPDATE clients SET callback_at = %s, updated_at = NOW() WHERE id = %s;",
            (dt, cid),
        )


def clear_callback(cid):
    with db() as cur:
        cur.execute("UPDATE clients SET callback_at = NULL WHERE id = %s;", (cid,))


def count_due_callbacks():
    with db() as cur:
        cur.execute(
            "SELECT COUNT(*) FROM clients WHERE callback_at IS NOT NULL AND callback_at <= NOW() "
            "AND status NOT IN ('client', 'refused', 'not_target', 'not_called');"
        )
        return cur.fetchone()[0]


def get_due_callback():
    with db(True) as cur:
        cur.execute(
            "SELECT * FROM clients WHERE callback_at IS NOT NULL AND callback_at <= NOW() "
            "AND status NOT IN ('client', 'refused', 'not_target', 'not_called') "
            "ORDER BY callback_at, id LIMIT 1;"
        )
        return cur.fetchone()


def get_last_changed():
    with db(True) as cur:
        cur.execute(
            "SELECT * FROM clients WHERE priority IS NOT NULL AND status <> 'not_called' "
            "ORDER BY updated_at DESC NULLS LAST, id DESC LIMIT 1;"
        )
        return cur.fetchone()


def parse_cb_date(s):
    s = (s or "").strip().lower()
    today = date.today()
    if s == "сегодня":
        return today
    if s == "завтра":
        return today + timedelta(days=1)
    if s == "послезавтра":
        return today + timedelta(days=2)
    m = re.match(r"^через\s+(\d+)\s*(?:день|дня|дней)$", s)
    if m:
        return today + timedelta(days=int(m.group(1)))
    if s == "через неделю":
        return today + timedelta(days=7)
    m = re.match(r"^(\d{1,2})[.\-/](\d{1,2})(?:[.\-/](\d{2,4}))?$", s)
    if m:
        d, mo = int(m.group(1)), int(m.group(2))
        y = m.group(3)
        if y:
            y = int(y)
            if y < 100:
                y += 2000
        else:
            y = today.year
        try:
            dt = date(y, mo, d)
        except ValueError:
            return None
        if not m.group(3) and dt < today:
            try:
                dt = date(y + 1, mo, d)
            except ValueError:
                return None
        return dt
    return None


def get_client(cid):
    with db(True) as cur:
        cur.execute("SELECT * FROM clients WHERE id = %s;", (cid,))
        return cur.fetchone()


def get_cities():
    with db() as cur:
        if BUR_ONLY_CAND:
            cur.execute(
                "SELECT DISTINCT city FROM clients WHERE city IS NOT NULL AND city <> '' "
                "AND priority IS NOT NULL ORDER BY city;"
            )
        else:
            cur.execute(
                "SELECT DISTINCT city FROM clients WHERE city IS NOT NULL AND city <> '' ORDER BY city;"
            )
        return [r[0] for r in cur.fetchall()]


def get_city_clients(city, only_candidates=None):
    if only_candidates is None:
        only_candidates = BUR_ONLY_CAND
    if only_candidates:
        where = "city = %s AND priority IS NOT NULL"
        order = "priority, contact_score DESC NULLS LAST, id"
    else:
        where = "city = %s"
        order = f"{REL_ORDER_SQL}, id"
    with db(True) as cur:
        cur.execute(f"SELECT * FROM clients WHERE {where} ORDER BY {order};", (city,))
        return cur.fetchall()


def count_relevance(items):
    return (
        sum(1 for x in items if x["relevance"] == "A"),
        sum(1 for x in items if x["relevance"] == "B"),
        sum(1 for x in items if x["relevance"] == "C"),
    )


# ───────────────────────── Вспомогательное ─────────────────────────
def safe_edit(call, text, markup=None):
    try:
        bot.edit_message_text(
            text, call.message.chat.id, call.message.message_id,
            reply_markup=markup, parse_mode="HTML",
        )
    except telebot.apihelper.ApiTelegramException as e:
        if "message is not modified" not in str(e):
            print(f"[!] edit_message_text: {e}")


def get_apify_balance():
    if not APIFY_TOKEN:
        return "⚠️ Токен Apify не настроен."
    try:
        r = requests.get(
            "https://api.apify.com/v2/users/me/limits",
            headers={"Authorization": f"Bearer {APIFY_TOKEN}"},
            timeout=15,
        )
        d = r.json().get("data", {})
        used = d.get("current", {}).get("monthlyUsageUsd", 0) or 0
        limit = d.get("limits", {}).get("maxMonthlyUsageUsd") or d.get("maxMonthlyUsageUsd") or 5
        rem = limit - used
        pct = int(used / limit * 100) if limit else 0
        return (
            f"💰 <b>Баланс Apify</b>\n\n"
            f"Потрачено: <b>${used:.2f}</b> из ${limit:.2f}\n"
            f"Остаток:   <b>${rem:.2f}</b>  ({pct}%)\n\n"
            f"💡 Хватит на <b>~{int(rem / 0.15) if rem > 0 else 0}</b> городов\n"
            f"📅 Следующие $5 придут ~7-го числа"
        )
    except Exception as e:
        return f"⚠️ Ошибка: {esc(str(e))}"


# ───────────────────────── Клавиатуры ─────────────────────────
def main_menu():
    m = types.InlineKeyboardMarkup(row_width=2)
    m.add(
        types.InlineKeyboardButton("🌤 Погода", callback_data="menu:weather"),
        types.InlineKeyboardButton("🏢 Буровые", callback_data="menu:bur"),
    )
    m.add(
        types.InlineKeyboardButton("📋 CRM", callback_data="crm:menu"),
        types.InlineKeyboardButton("💰 Баланс", callback_data="menu:balance"),
    )
    return m


def back_to_menu_btn():
    m = types.InlineKeyboardMarkup()
    m.add(types.InlineKeyboardButton("🏠 В меню", callback_data="menu:start"))
    return m


def filter_desc():
    p = f"приоритет {CRM_FILTER['prio']}" if CRM_FILTER.get("prio") else "все приоритеты"
    c = CRM_FILTER.get("city") or "все города"
    return f"{p} · {c}"


def crm_menu():
    f = CRM_FILTER
    prio = f["prio"] or None
    city = f["city"] or None
    queue = count_queue("not_called", prio, city)
    skipped = count_queue("skipped", prio, city)
    due = count_due_callbacks()
    m = types.InlineKeyboardMarkup(row_width=3)
    m.add(types.InlineKeyboardButton(f"📞 Обзвон ({queue})", callback_data="crm:next"))
    if due > 0:
        m.add(types.InlineKeyboardButton(f"📅 Перезвоны ({due})", callback_data="crm:cbn"))
    if skipped > 0:
        m.add(types.InlineKeyboardButton(f"⏭ Пропущенные ({skipped})", callback_data="crm:skipped"))
    m.row(
        types.InlineKeyboardButton("🏷 1", callback_data="crm:prio:1"),
        types.InlineKeyboardButton("🏷 2", callback_data="crm:prio:2"),
        types.InlineKeyboardButton("🏷 3", callback_data="crm:prio:3"),
    )
    m.add(types.InlineKeyboardButton("🏷 Все приоритеты", callback_data="crm:prio:0"))
    if city:
        m.add(types.InlineKeyboardButton(f"🏙 {city} ✖️", callback_data="crm:cityclear"))
    else:
        m.add(types.InlineKeyboardButton("🏙 Выбрать город", callback_data="crm:citypick"))
    m.add(types.InlineKeyboardButton("🕘 Вернуть последнюю в очередь", callback_data="crm:undo"))
    m.add(types.InlineKeyboardButton("🏠 В меню", callback_data="menu:start"))
    return m


def client_card_markup(cid, map_url=""):
    m = types.InlineKeyboardMarkup(row_width=2)
    if map_url:
        m.add(types.InlineKeyboardButton("🗺 Открыть в 2ГИС", url=map_url))
    m.add(
        types.InlineKeyboardButton("📞 Дозвонились", callback_data=f"crm:set:{cid}:called"),
        types.InlineKeyboardButton("📨 КП", callback_data=f"crm:set:{cid}:kp_sent"),
    )
    m.add(
        types.InlineKeyboardButton("🤔 Думает", callback_data=f"crm:set:{cid}:thinking"),
        types.InlineKeyboardButton("✅ Клиент", callback_data=f"crm:set:{cid}:client"),
    )
    m.add(
        types.InlineKeyboardButton("❌ Отказ", callback_data=f"crm:set:{cid}:refused"),
        types.InlineKeyboardButton("⏭ Пропустить", callback_data=f"crm:set:{cid}:skipped"),
    )
    m.add(
        types.InlineKeyboardButton("📝 Заметка", callback_data=f"crm:note:{cid}"),
        types.InlineKeyboardButton("📅 Перезвонить", callback_data=f"crm:cbdate:{cid}"),
    )
    m.add(types.InlineKeyboardButton("🚫 Нецелевая", callback_data=f"crm:set:{cid}:not_target"))
    m.add(types.InlineKeyboardButton("◀️ В CRM", callback_data="crm:menu"))
    return m


def skipped_card_markup(cid):
    # crm:sets — действие из списка пропущенных (после него показываем следующий пропущенный)
    m = types.InlineKeyboardMarkup(row_width=2)
    m.add(
        types.InlineKeyboardButton("↩️ В очередь", callback_data=f"crm:sets:{cid}:not_called"),
        types.InlineKeyboardButton("📞 Дозвонились", callback_data=f"crm:sets:{cid}:called"),
    )
    m.add(
        types.InlineKeyboardButton("📨 КП", callback_data=f"crm:sets:{cid}:kp_sent"),
        types.InlineKeyboardButton("❌ Отказ", callback_data=f"crm:sets:{cid}:refused"),
    )
    m.add(types.InlineKeyboardButton("🚫 Нецелевая", callback_data=f"crm:sets:{cid}:not_target"))
    m.add(types.InlineKeyboardButton("⏭ Следующий пропущенный", callback_data="crm:skipped"))
    m.add(types.InlineKeyboardButton("◀️ В CRM", callback_data="crm:menu"))
    return m


def cities_menu(page=0):
    cities = get_cities()
    total_pages = max(1, (len(cities) + CITIES_PER_PAGE - 1) // CITIES_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    start = page * CITIES_PER_PAGE
    m = types.InlineKeyboardMarkup(row_width=3)
    btns = [
        types.InlineKeyboardButton(c, callback_data=f"city:{start + i}")
        for i, c in enumerate(cities[start:start + CITIES_PER_PAGE])
    ]
    if btns:
        m.add(*btns)
    if total_pages > 1:
        prev_btn = types.InlineKeyboardButton("◀️", callback_data=f"cities:{page - 1}") if page > 0 else types.InlineKeyboardButton("·", callback_data="noop")
        info = types.InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop")
        nxt = types.InlineKeyboardButton("▶️", callback_data=f"cities:{page + 1}") if page < total_pages - 1 else types.InlineKeyboardButton("·", callback_data="noop")
        m.row(prev_btn, info, nxt)
    m.add(types.InlineKeyboardButton(
        f"🏷 Только кандидаты ТБСУ: {'ВКЛ' if BUR_ONLY_CAND else 'ВЫКЛ'}",
        callback_data="bur:toggle"))
    m.add(types.InlineKeyboardButton("◀️ В меню", callback_data="menu:start"))
    return len(cities), m


# ───────────────────────── Рендер ─────────────────────────
def render_companies(city_idx, page):
    cities = get_cities()
    if city_idx >= len(cities):
        return "Город не найден.", back_to_menu_btn()
    city = cities[city_idx]
    items = get_city_clients(city)
    total = len(items)
    a, b, c = count_relevance(items)
    total_pages = max(1, (total + PER_PAGE - 1) // PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    start = page * PER_PAGE
    chunk = items[start:start + PER_PAGE]

    mode = " · 🏷 только кандидаты ТБСУ" if BUR_ONLY_CAND else ""
    text = f"🏢 <b>{esc(city)}</b> — всего {total}{mode}\n⭐ {a}  ○ {b}  · {c}\n\n"
    for i, item in enumerate(chunk, start=start + 1):
        mark = RELEVANCE_LABEL.get(item["relevance"], "")
        status_e = STATUS_EMOJI.get(item["status"], "")
        pr = f"🏷{item['priority']} " if item.get("priority") else ""
        text += (
            f"{mark} <b>{i}. {esc(item['name'])}</b>  {pr}{status_e}\n"
            f"📞 {esc(item['phone'] or '—')}\n✉️ {esc(item['email'] or '—')}\n\n"
        )
    text += f"Страница {page + 1} из {total_pages}"

    m = types.InlineKeyboardMarkup(row_width=5)
    prev_btn = types.InlineKeyboardButton("◀️", callback_data=f"page:{city_idx}:{page - 1}") if page > 0 else types.InlineKeyboardButton("·", callback_data="noop")
    info = types.InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop")
    nxt = types.InlineKeyboardButton("▶️", callback_data=f"page:{city_idx}:{page + 1}") if page < total_pages - 1 else types.InlineKeyboardButton("·", callback_data="noop")
    m.row(prev_btn, info, nxt)
    num_btns = [
        types.InlineKeyboardButton(str(start + i + 1), callback_data=f"comp:{city_idx}:{page}:{item['id']}")
        for i, item in enumerate(chunk)
    ]
    if num_btns:
        m.row(*num_btns)
    m.add(types.InlineKeyboardButton(
        f"🏷 Только кандидаты ТБСУ: {'ВКЛ' if BUR_ONLY_CAND else 'ВЫКЛ'}",
        callback_data=f"bur:tg:{city_idx}:{page}"))
    m.add(types.InlineKeyboardButton("◀️ К городам", callback_data="menu:bur"))
    m.add(types.InlineKeyboardButton("🏠 В меню", callback_data="menu:start"))
    return text, m


def candidate_lines(client):
    out = ""
    if client.get("priority"):
        out += f"🏷 Приоритет {client['priority']} · {esc(client.get('grp') or '')}\n"
    if (client.get("reason") or "").strip():
        out += f"📄 {esc(client['reason'].strip())}\n"
    if (client.get("address") or "").strip():
        out += f"📍 {esc(client['address'].strip())}\n"
    return out


def render_company_card(city_idx, page, cid):
    client = get_client(cid)
    back = types.InlineKeyboardMarkup(row_width=2)
    if not client:
        back.add(types.InlineKeyboardButton("↩️ К списку", callback_data=f"page:{city_idx}:{page}"))
        return "Компания не найдена.", back

    status = STATUS_LABELS.get(client["status"], client["status"])
    mark = RELEVANCE_LABEL.get(client["relevance"], "")
    text = (
        f"{mark} <b>{esc(client['name'])}</b>\n\n"
        f"🏙 {esc(client['city'] or '—')}\n"
        + candidate_lines(client)
        + f"📞 {esc(client['phone'] or '—')}\n"
        f"✉️ {esc(client['email'] or '—')}\n\n"
        f"📊 Статус: {status}\n"
        + (f"📝 Заметка: {esc(client.get('note') or '')}\n" if (client.get('note') or '').strip() else "")
        + "\nВыбери новое действие:"
    )
    p = f"{city_idx}:{page}:{cid}"
    back.add(
        types.InlineKeyboardButton("📞 Дозвонились", callback_data=f"cs:{p}:called"),
        types.InlineKeyboardButton("📨 КП", callback_data=f"cs:{p}:kp_sent"),
    )
    back.add(
        types.InlineKeyboardButton("🤔 Думает", callback_data=f"cs:{p}:thinking"),
        types.InlineKeyboardButton("✅ Клиент", callback_data=f"cs:{p}:client"),
    )
    back.add(
        types.InlineKeyboardButton("❌ Отказ", callback_data=f"cs:{p}:refused"),
        types.InlineKeyboardButton("⏭ Пропустить", callback_data=f"cs:{p}:skipped"),
    )
    back.add(types.InlineKeyboardButton("🚫 Нецелевая", callback_data=f"cs:{p}:not_target"))
    back.add(types.InlineKeyboardButton("📝 Заметка", callback_data=f"cnote:{city_idx}:{page}:{cid}"))
    if client["status"] != "not_called":
        back.add(types.InlineKeyboardButton("↩️ Вернуть в очередь", callback_data=f"cs:{p}:not_called"))
    if (client.get("map_url") or "").strip():
        back.add(types.InlineKeyboardButton("🗺 Открыть в 2ГИС", url=client["map_url"].strip()))
    back.add(types.InlineKeyboardButton("↩️ К списку", callback_data=f"page:{city_idx}:{page}"))
    back.add(types.InlineKeyboardButton("🏠 В меню", callback_data="menu:start"))
    return text, back


def render_client_card(client):
    if not client:
        skipped = count_queue("skipped", CRM_FILTER["prio"] or None, CRM_FILTER["city"] or None)
        m = types.InlineKeyboardMarkup()
        if skipped > 0:
            m.add(types.InlineKeyboardButton(f"⏭ К пропущенным ({skipped})", callback_data="crm:skipped"))
        head = "✅ <b>Очередь пуста!</b>"
        if CRM_FILTER["prio"] or CRM_FILTER["city"]:
            head += f"\n🎚 Фильтр: {esc(filter_desc())}"
            m.add(types.InlineKeyboardButton("✖️ Сбросить фильтр", callback_data="crm:reset"))
        m.add(types.InlineKeyboardButton("◀️ В CRM", callback_data="crm:menu"))
        return head, m
    mark = RELEVANCE_LABEL.get(client["relevance"], "")
    status = STATUS_LABELS.get(client["status"], client["status"])
    queue = count_queue("not_called", CRM_FILTER["prio"] or None, CRM_FILTER["city"] or None)
    text = (
        f"{mark} <b>{esc(client['name'])}</b>\n\n🏙 {esc(client['city'] or '—')}\n"
        + candidate_lines(client)
        + f"📞 {esc(client['phone'] or '—')}\n✉️ {esc(client['email'] or '—')}\n"
        f"📊 Статус: {status}\n"
        + (f"📝 Заметка: {esc(client.get('note') or '')}\n" if (client.get('note') or '').strip() else "")
        + (f"🎚 Фильтр: {esc(filter_desc())}\n" if (CRM_FILTER["prio"] or CRM_FILTER["city"]) else "")
        + f"📋 Осталось: <b>{queue}</b>\n\nВыбери действие:"
    )
    return text, client_card_markup(client["id"], client.get("map_url") or "")


def render_skipped_card(client):
    if not client:
        return "✅ Пропущенных нет!", crm_menu()
    skipped = count_queue("skipped", CRM_FILTER["prio"] or None, CRM_FILTER["city"] or None)
    text = (
        f"⏭ <b>{esc(client['name'])}</b>\n\n🏙 {esc(client['city'] or '—')}\n"
        f"📞 {esc(client['phone'] or '—')}\n✉️ {esc(client['email'] or '—')}\n"
        f"📊 {STATUS_LABELS.get(client['status'], client['status'])}\n"
        f"⏭ Всего пропущено: <b>{skipped}</b>"
    )
    return text, skipped_card_markup(client["id"])


CITY_PICK_PER_PAGE = 30


def queue_cities():
    with db() as cur:
        cur.execute(
            "SELECT city, COUNT(*) FROM clients WHERE status = 'not_called' AND priority IS NOT NULL "
            "AND city IS NOT NULL AND city <> '' GROUP BY city ORDER BY COUNT(*) DESC, city;"
        )
        return cur.fetchall()


def render_city_picker(page=0):
    rows = queue_cities()
    total = len(rows)
    total_pages = max(1, (total + CITY_PICK_PER_PAGE - 1) // CITY_PICK_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    start = page * CITY_PICK_PER_PAGE
    m = types.InlineKeyboardMarkup(row_width=3)
    btns = [
        types.InlineKeyboardButton(f"{city} ({cnt})", callback_data=f"crm:cityset:{city}")
        for city, cnt in rows[start:start + CITY_PICK_PER_PAGE]
    ]
    if btns:
        m.add(*btns)
    if total_pages > 1:
        prev_btn = types.InlineKeyboardButton("◀️", callback_data=f"crm:citypick:{page - 1}") if page > 0 else types.InlineKeyboardButton("·", callback_data="noop")
        info = types.InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop")
        nxt = types.InlineKeyboardButton("▶️", callback_data=f"crm:citypick:{page + 1}") if page < total_pages - 1 else types.InlineKeyboardButton("·", callback_data="noop")
        m.row(prev_btn, info, nxt)
    m.add(types.InlineKeyboardButton("◀️ В CRM", callback_data="crm:menu"))
    return f"🏙 Выбери город (всего {total}, стр. {page + 1}/{total_pages}):", m


def render_due_card(client):
    if not client:
        return "✅ Перезвонов на сегодня нет!", crm_menu()
    due = count_due_callbacks()
    dt = client.get("callback_at")
    when = dt.strftime("%d.%m.%Y") if dt else "—"
    text = (
        f"📅 <b>{esc(client['name'])}</b>\n\n🏙 {esc(client['city'] or '—')}\n"
        + candidate_lines(client)
        + f"📞 {esc(client['phone'] or '—')}\n✉️ {esc(client['email'] or '—')}\n"
        f"📊 {STATUS_LABELS.get(client['status'], client['status'])}\n"
        f"📅 Перезвонить: <b>{when}</b>\n"
        + (f"📝 Заметка: {esc(client.get('note') or '')}\n" if (client.get("note") or "").strip() else "")
        + f"⏰ Всего к перезвону: <b>{due}</b>"
    )
    m = types.InlineKeyboardMarkup(row_width=2)
    m.add(
        types.InlineKeyboardButton("📞 Дозвонились", callback_data=f"cbc:{client['id']}:called"),
        types.InlineKeyboardButton("📨 КП", callback_data=f"cbc:{client['id']}:kp_sent"),
    )
    m.add(
        types.InlineKeyboardButton("🤔 Думает", callback_data=f"cbc:{client['id']}:thinking"),
        types.InlineKeyboardButton("✅ Клиент", callback_data=f"cbc:{client['id']}:client"),
    )
    m.add(
        types.InlineKeyboardButton("❌ Отказ", callback_data=f"cbc:{client['id']}:refused"),
        types.InlineKeyboardButton("⏭ Пропустить", callback_data=f"cbc:{client['id']}:skipped"),
    )
    m.add(types.InlineKeyboardButton("📅 Другая дата", callback_data=f"crm:cbdate:{client['id']}"))
    m.add(types.InlineKeyboardButton("🚫 Нецелевая", callback_data=f"cbc:{client['id']}:not_target"))
    m.add(types.InlineKeyboardButton("◀️ В CRM", callback_data="crm:menu"))
    return text, m


def render_undo_card(client):
    if not client:
        return "Нет компаний с изменённым статусом.", crm_menu()
    text = (
        f"🕘 <b>Последняя изменённая</b>\n\n"
        f"<b>{esc(client['name'])}</b>\n\n🏙 {esc(client['city'] or '—')}\n"
        f"📞 {esc(client['phone'] or '—')}\n"
        f"📊 Статус: {STATUS_LABELS.get(client['status'], client['status'])}\n"
        + (f"📝 Заметка: {esc(client.get('note') or '')}\n" if (client.get("note") or "").strip() else "")
    )
    m = types.InlineKeyboardMarkup()
    m.add(types.InlineKeyboardButton("↩️ Вернуть в очередь", callback_data=f"crm:back:{client['id']}"))
    m.add(types.InlineKeyboardButton("◀️ В CRM", callback_data="crm:menu"))
    return text, m


def show_crm_menu(call):
    total, stats = get_stats()
    f = CRM_FILTER
    text = ("📋 <b>CRM — учёт клиентов</b>\n\n"
            f"Всего в базе: <b>{total}</b>\n"
            f"🎯 В очереди обзвона (кандидаты ТБСУ): <b>{count_queue('not_called', f['prio'] or None, f['city'] or None)}</b>\n"
            f"🎚 Фильтр: {esc(filter_desc())}\n\n")
    for key, label in STATUS_LABELS.items():
        text += f"{label}: <b>{stats.get(key, 0)}</b>\n"
    safe_edit(call, text, crm_menu())


# ───────────────────────── Команды ─────────────────────────
@bot.message_handler(commands=['myid'])
def cmd_myid(message):
    bot.send_message(message.chat.id, f"Твой Telegram ID: <code>{message.from_user.id}</code>", parse_mode="HTML")


@bot.message_handler(commands=['start'])
def cmd_start(message):
    WEATHER_WAIT.discard(message.chat.id)
    NOTE_WAIT.pop(message.chat.id, None)
    CB_WAIT.pop(message.chat.id, None)
    bot.send_message(
        message.chat.id,
        f"Привет, {esc(message.from_user.first_name or '')}! Выбери раздел:",
        reply_markup=main_menu(), parse_mode="HTML",
    )


# ───────────────────────── Меню ─────────────────────────
@bot.callback_query_handler(func=lambda call: call.data == "menu:start")
def cb_menu_start(call):
    bot.answer_callback_query(call.id)
    WEATHER_WAIT.discard(call.message.chat.id)
    safe_edit(call, "Выбери раздел:", main_menu())


@bot.callback_query_handler(func=lambda call: call.data == "menu:weather")
def cb_menu_weather(call):
    bot.answer_callback_query(call.id)
    WEATHER_WAIT.add(call.message.chat.id)
    safe_edit(call, "🌤 Напиши город:", back_to_menu_btn())


@bot.callback_query_handler(func=lambda call: call.data == "menu:balance")
def cb_menu_balance(call):
    bot.answer_callback_query(call.id, "Считаю...")
    text = get_apify_balance()
    m = types.InlineKeyboardMarkup()
    m.add(types.InlineKeyboardButton("🔄 Обновить", callback_data="menu:balance"))
    m.add(types.InlineKeyboardButton("🏠 В меню", callback_data="menu:start"))
    safe_edit(call, text, m)


@bot.callback_query_handler(func=lambda call: call.data == "menu:bur" or call.data.startswith("cities:"))
def cb_menu_bur(call):
    bot.answer_callback_query(call.id)
    page = int(call.data.split(":")[1]) if call.data.startswith("cities:") else 0
    count, markup = cities_menu(page)
    if not count:
        safe_edit(call, "База пуста.", back_to_menu_btn())
        return
    mode = " · 🏷 только кандидаты ТБСУ" if BUR_ONLY_CAND else ""
    safe_edit(call, f"🏢 Выбери город ({count}){mode}:", markup)


@bot.callback_query_handler(func=lambda call: call.data == "bur:toggle")
def cb_bur_toggle(call):
    global BUR_ONLY_CAND
    BUR_ONLY_CAND = not BUR_ONLY_CAND
    bot.answer_callback_query(
        call.id, "Только кандидаты: ВКЛ" if BUR_ONLY_CAND else "Только кандидаты: ВЫКЛ")
    count, markup = cities_menu(0)
    if not count:
        safe_edit(call, "База пуста.", back_to_menu_btn())
        return
    mode = " · 🏷 только кандидаты ТБСУ" if BUR_ONLY_CAND else ""
    safe_edit(call, f"🏢 Выбери город ({count}){mode}:", markup)


@bot.callback_query_handler(func=lambda call: call.data.startswith("bur:tg:"))
def cb_bur_tg(call):
    global BUR_ONLY_CAND
    _, _, city_idx, page = call.data.split(":")
    city_idx, page = int(city_idx), int(page)
    cities_before = get_cities()
    city_name = cities_before[city_idx] if 0 <= city_idx < len(cities_before) else None
    BUR_ONLY_CAND = not BUR_ONLY_CAND
    bot.answer_callback_query(
        call.id, "Только кандидаты: ВКЛ" if BUR_ONLY_CAND else "Только кандидаты: ВЫКЛ")
    if city_name:
        cities_after = get_cities()
        if city_name in cities_after:
            text, markup = render_companies(cities_after.index(city_name), 0)
            safe_edit(call, text, markup)
            return
        if BUR_ONLY_CAND:
            count, markup = cities_menu(0)
            safe_edit(
                call,
                f"В городе {esc(city_name)} нет кандидатов ТБСУ.\n\n🏢 Выбери город ({count}):",
                markup,
            )
            return
    text, markup = render_companies(city_idx, page)
    safe_edit(call, text, markup)


@bot.callback_query_handler(func=lambda call: call.data.startswith("city:"))
def cb_city(call):
    bot.answer_callback_query(call.id)
    idx = int(call.data.split(":")[1])
    text, markup = render_companies(idx, 0)
    safe_edit(call, text, markup)


@bot.callback_query_handler(func=lambda call: call.data.startswith("page:"))
def cb_page(call):
    bot.answer_callback_query(call.id)
    _, city_idx, page = call.data.split(":")
    text, markup = render_companies(int(city_idx), int(page))
    safe_edit(call, text, markup)


@bot.callback_query_handler(func=lambda call: call.data.startswith("comp:"))
def cb_comp(call):
    bot.answer_callback_query(call.id)
    NOTE_WAIT.pop(call.message.chat.id, None)
    CB_WAIT.pop(call.message.chat.id, None)
    _, city_idx, page, cid = call.data.split(":")
    text, markup = render_company_card(int(city_idx), int(page), int(cid))
    safe_edit(call, text, markup)


@bot.callback_query_handler(func=lambda call: call.data.startswith("cs:"))
def cb_cs(call):
    _, city_idx, page, cid, status = call.data.split(":")
    set_status(int(cid), status)
    bot.answer_callback_query(call.id, f"Статус: {STATUS_LABELS.get(status, status)}")
    text, markup = render_company_card(int(city_idx), int(page), int(cid))
    safe_edit(call, text, markup)


@bot.callback_query_handler(func=lambda call: call.data == "noop")
def cb_noop(call):
    bot.answer_callback_query(call.id)


# ───────────────────────── CRM ─────────────────────────
@bot.callback_query_handler(func=lambda call: call.data == "crm:menu")
def cb_crm_menu(call):
    bot.answer_callback_query(call.id)
    show_crm_menu(call)


@bot.callback_query_handler(func=lambda call: call.data == "crm:next")
def cb_crm_next(call):
    bot.answer_callback_query(call.id)
    NOTE_WAIT.pop(call.message.chat.id, None)
    CB_WAIT.pop(call.message.chat.id, None)
    text, markup = render_client_card(get_next_client("not_called", CRM_FILTER["prio"] or None, CRM_FILTER["city"] or None))
    safe_edit(call, text, markup)


@bot.callback_query_handler(func=lambda call: call.data == "crm:skipped")
def cb_crm_skipped(call):
    bot.answer_callback_query(call.id)
    text, markup = render_skipped_card(get_next_client("skipped", CRM_FILTER["prio"] or None, CRM_FILTER["city"] or None))
    safe_edit(call, text, markup)


@bot.callback_query_handler(func=lambda call: call.data.startswith("crm:set:") or call.data.startswith("crm:sets:"))
def cb_crm_set(call):
    parts = call.data.split(":")
    from_skipped = parts[1] == "sets"
    cid, status = int(parts[2]), parts[3]
    set_status(cid, status)
    bot.answer_callback_query(call.id, f"Статус: {STATUS_LABELS.get(status, status)}")
    if from_skipped:
        text, markup = render_skipped_card(get_next_client("skipped", CRM_FILTER["prio"] or None, CRM_FILTER["city"] or None))
    else:
        text, markup = render_client_card(get_next_client("not_called", CRM_FILTER["prio"] or None, CRM_FILTER["city"] or None))
    safe_edit(call, text, markup)


@bot.callback_query_handler(func=lambda call: call.data == "crm:cbn")
def cb_crm_cbn(call):
    bot.answer_callback_query(call.id)
    NOTE_WAIT.pop(call.message.chat.id, None)
    CB_WAIT.pop(call.message.chat.id, None)
    text, markup = render_due_card(get_due_callback())
    safe_edit(call, text, markup)


@bot.callback_query_handler(func=lambda call: call.data.startswith("cbc:"))
def cb_cbc(call):
    _, cid, status = call.data.split(":")
    cid = int(cid)
    set_status(cid, status)
    clear_callback(cid)
    bot.answer_callback_query(call.id, f"Статус: {STATUS_LABELS.get(status, status)}")
    text, markup = render_due_card(get_due_callback())
    safe_edit(call, text, markup)


@bot.callback_query_handler(func=lambda call: call.data == "crm:undo")
def cb_crm_undo(call):
    bot.answer_callback_query(call.id)
    NOTE_WAIT.pop(call.message.chat.id, None)
    CB_WAIT.pop(call.message.chat.id, None)
    text, markup = render_undo_card(get_last_changed())
    safe_edit(call, text, markup)


@bot.callback_query_handler(func=lambda call: call.data.startswith("crm:back:"))
def cb_crm_back(call):
    cid = int(call.data.split(":")[2])
    set_status(cid, "not_called")
    clear_callback(cid)
    bot.answer_callback_query(call.id, "↩️ Возвращена в очередь")
    show_crm_menu(call)


def open_after_filter(call):
    client = get_next_client("not_called", CRM_FILTER["prio"] or None, CRM_FILTER["city"] or None)
    text, markup = render_client_card(client)
    safe_edit(call, text, markup)


@bot.callback_query_handler(func=lambda call: call.data.startswith("crm:prio:"))
def cb_crm_prio(call):
    CRM_FILTER["prio"] = int(call.data.split(":")[2])
    bot.answer_callback_query(call.id)
    open_after_filter(call)


@bot.callback_query_handler(func=lambda call: call.data == "crm:citypick" or call.data.startswith("crm:citypick:"))
def cb_crm_citypick(call):
    page = 0
    parts = call.data.split(":")
    if len(parts) > 2:
        try:
            page = int(parts[2])
        except ValueError:
            page = 0
    bot.answer_callback_query(call.id)
    text, markup = render_city_picker(page)
    safe_edit(call, text, markup)


@bot.callback_query_handler(func=lambda call: call.data.startswith("crm:cityset:"))
def cb_crm_cityset(call):
    CRM_FILTER["city"] = call.data.split(":", 2)[2]
    bot.answer_callback_query(call.id)
    open_after_filter(call)


@bot.callback_query_handler(func=lambda call: call.data == "crm:cityclear")
def cb_crm_cityclear(call):
    CRM_FILTER["city"] = ""
    bot.answer_callback_query(call.id)
    open_after_filter(call)


@bot.callback_query_handler(func=lambda call: call.data == "crm:reset")
def cb_crm_reset(call):
    CRM_FILTER["prio"] = 0
    CRM_FILTER["city"] = ""
    bot.answer_callback_query(call.id, "Фильтр сброшен")
    show_crm_menu(call)


@bot.callback_query_handler(func=lambda call: call.data.startswith("crm:note:"))
def cb_crm_note(call):
    cid = int(call.data.split(":")[2])
    client = get_client(cid)
    if not client:
        bot.answer_callback_query(call.id)
        return
    NOTE_WAIT[call.message.chat.id] = ("crm", cid)
    CB_WAIT.pop(call.message.chat.id, None)
    bot.answer_callback_query(call.id)
    m = types.InlineKeyboardMarkup()
    m.add(types.InlineKeyboardButton("✖️ Отмена", callback_data="crm:nocancel"))
    bot.send_message(
        call.message.chat.id,
        f"📝 Напиши заметку для <b>{esc(client['name'])}</b>:",
        reply_markup=m, parse_mode="HTML",
    )


@bot.callback_query_handler(func=lambda call: call.data.startswith("cnote:"))
def cb_cnote(call):
    _, city_idx, page, cid = call.data.split(":")
    cid = int(cid)
    client = get_client(cid)
    if not client:
        bot.answer_callback_query(call.id)
        return
    NOTE_WAIT[call.message.chat.id] = ("comp", int(city_idx), int(page), cid)
    CB_WAIT.pop(call.message.chat.id, None)
    bot.answer_callback_query(call.id)
    m = types.InlineKeyboardMarkup()
    m.add(types.InlineKeyboardButton("✖️ Отмена", callback_data="crm:nocancel"))
    bot.send_message(
        call.message.chat.id,
        f"📝 Напиши заметку для <b>{esc(client['name'])}</b>:",
        reply_markup=m, parse_mode="HTML",
    )


@bot.callback_query_handler(func=lambda call: call.data.startswith("crm:cbdate:"))
def cb_crm_cbdate(call):
    cid = int(call.data.split(":")[2])
    client = get_client(cid)
    if not client:
        bot.answer_callback_query(call.id)
        return
    CB_WAIT[call.message.chat.id] = cid
    NOTE_WAIT.pop(call.message.chat.id, None)
    bot.answer_callback_query(call.id)
    m = types.InlineKeyboardMarkup()
    m.add(types.InlineKeyboardButton("✖️ Отмена", callback_data="crm:nocancel"))
    bot.send_message(
        call.message.chat.id,
        f"📅 Когда перезвонить <b>{esc(client['name'])}</b>?\n\n"
        "Напиши дату: <code>15.01</code>, <code>15.01.2027</code>, «завтра», «через 3 дня».",
        reply_markup=m, parse_mode="HTML",
    )


@bot.callback_query_handler(func=lambda call: call.data == "crm:nocancel")
def cb_nocancel(call):
    NOTE_WAIT.pop(call.message.chat.id, None)
    CB_WAIT.pop(call.message.chat.id, None)
    bot.answer_callback_query(call.id, "Отменено")
    try:
        bot.edit_message_text("✖️ Отменено.", call.message.chat.id, call.message.message_id)
    except Exception:
        pass


# ───────────────────────── Погода ─────────────────────────
WEATHER_DESC = {0: "Ясно ☀️", 1: "В основном ясно 🌤️", 2: "Переменная облачность ⛅", 3: "Пасмурно ☁️", 45: "Туман 🌫️", 48: "Иней 🌫️", 51: "Морось 🌦️", 53: "Морось 🌦️", 55: "Морось 🌦️", 61: "Дождь 🌧️", 63: "Дождь 🌧️", 65: "Ливень 🌧️", 71: "Снег ❄️", 73: "Снег ❄️", 75: "Сильный снег ❄️", 80: "Ливень 🌦️", 81: "Ливень 🌦️", 82: "Сильный ливень 🌦️", 95: "Гроза ⛈️", 96: "Гроза с градом ⛈️", 99: "Гроза с градом ⛈️"}
WTTR = {"Sunny": "Ясно ☀️", "Clear": "Ясно ☀️", "Partly cloudy": "Переменная облачность ⛅", "Cloudy": "Облачно ☁️", "Overcast": "Пасмурно ☁️", "Mist": "Дымка 🌫️", "Fog": "Туман 🌫️", "Patchy rain nearby": "Местами дождь 🌦️", "Light rain": "Небольшой дождь 🌧️", "Moderate rain": "Дождь 🌧️", "Heavy rain": "Сильный дождь 🌧️", "Light drizzle": "Слабая морось 🌦️", "Light snow": "Небольшой снег ❄️", "Moderate snow": "Снег ❄️", "Heavy snow": "Сильный снег ❄️", "Blizzard": "Метель ❄️", "Sleet": "Мокрый снег 🌨️", "Thundery outbreaks possible": "Возможны грозы ⛈️", "Light rain shower": "Небольшой ливень 🌦️", "Moderate or heavy rain shower": "Сильный ливень 🌧️"}
COUNTRY_RU = {"Russia": "Россия", "Kazakhstan": "Казахстан", "Ukraine": "Украина", "Belarus": "Беларусь", "Norway": "Норвегия", "Sweden": "Швеция", "Finland": "Финляндия", "Denmark": "Дания", "Iceland": "Исландия", "Germany": "Германия", "France": "Франция", "Italy": "Италия", "Spain": "Испания", "Poland": "Польша", "Netherlands": "Нидерланды", "Turkey": "Турция", "China": "Китай", "Japan": "Япония", "USA": "США", "United States of America": "США", "United Kingdom": "Великобритания", "Canada": "Канада", "Georgia": "Грузия", "Armenia": "Армения", "Azerbaijan": "Азербайджан", "Uzbekistan": "Узбекистан", "Kyrgyzstan": "Кыргызстан", "Tajikistan": "Таджикистан", "Mongolia": "Монголия", "Egypt": "Египет"}


def try_open_meteo(city):
    try:
        geo = requests.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": city, "count": 1, "language": "ru"}, timeout=10,
        ).json()
        if not geo.get("results"):
            return "NOT_FOUND"
        loc = geo["results"][0]
        w = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": loc["latitude"], "longitude": loc["longitude"],
                "current": "temperature_2m,relative_humidity_2m,wind_speed_10m,weather_code",
                "timezone": "auto",
            },
            timeout=10,
        ).json()
        if "current" not in w:
            return None
        c = w["current"]
        country = COUNTRY_RU.get(loc.get("country", ""), loc.get("country", ""))
        return (
            f"📍 <b>{esc(loc['name'])}</b>, {esc(country)}\n"
            f"Погода: {WEATHER_DESC.get(c['weather_code'], '—')}\n"
            f"🌡️ <b>{c['temperature_2m']}°C</b>\n💧 {c['relative_humidity_2m']}%\n💨 {c['wind_speed_10m']} км/ч"
        )
    except Exception as e:
        print(e)
        return None


def try_wttr(city):
    try:
        r = requests.get(
            f"https://wttr.in/{quote(city)}", params={"format": "j1", "lang": "ru"}, timeout=15
        ).json()
        if "current_condition" not in r:
            return None
        c = r["current_condition"][0]
        desc = c["lang_ru"][0]["value"] if c.get("lang_ru") else c["weatherDesc"][0]["value"]
        desc = WTTR.get(desc, desc)
        country = ""
        if r.get("nearest_area"):
            a = r["nearest_area"][0]
            if a.get("country"):
                raw = a["country"][0]["value"]
                country = COUNTRY_RU.get(raw, raw)
        return (
            f"📍 <b>{esc(city.capitalize())}</b>, {esc(country)}\n"
            f"Погода: {esc(desc)}\n🌡️ <b>{c.get('temp_C', '?')}°C</b>\n"
            f"💧 {c.get('humidity', '?')}%\n💨 {c.get('windspeedKmph', '?')} км/ч"
        )
    except Exception as e:
        print(e)
        return None


@bot.message_handler(content_types=['text'], func=lambda m: True)
def on_text(message):
    chat_id = message.chat.id
    if chat_id in NOTE_WAIT:
        state = NOTE_WAIT.pop(chat_id)
        set_note(state[-1], (message.text or "").strip())
        if state[0] == "comp":
            text, markup = render_company_card(state[1], state[2], state[3])
        else:
            client = get_client(state[1])
            text, markup = render_client_card(client)
        bot.send_message(chat_id, "📝 Заметка сохранена.\n\n" + text, reply_markup=markup, parse_mode="HTML")
        return
    if chat_id in CB_WAIT:
        cid = CB_WAIT[chat_id]
        dt = parse_cb_date(message.text)
        if dt is None:
            bot.reply_to(message, "Не понял дату. Напиши, например: <code>15.01</code> или «завтра».", parse_mode="HTML")
            return
        CB_WAIT.pop(chat_id, None)
        client = get_client(cid)
        if client and client.get("status") in ("not_called", "skipped"):
            set_status(cid, "called")
        set_callback_at(cid, dt)
        bot.send_message(chat_id, f"📅 Перезвонить: <b>{dt.strftime('%d.%m.%Y')}</b>", parse_mode="HTML")
        text, markup = render_client_card(get_next_client("not_called", CRM_FILTER["prio"] or None, CRM_FILTER["city"] or None))
        bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")
        return
    # Погоду показываем только если нажата кнопка «🌤 Погода»
    if chat_id not in WEATHER_WAIT:
        bot.send_message(chat_id, "Выбери раздел:", reply_markup=main_menu())
        return
    try:
        city = message.text.strip()
        res = try_open_meteo(city)
        if res is None or res == "NOT_FOUND":
            res = try_wttr(city)
        if res is None:
            bot.reply_to(message, f"Не нашёл '{esc(city)}'.", parse_mode="HTML", reply_markup=back_to_menu_btn())
            return
        bot.reply_to(message, res, parse_mode="HTML", reply_markup=back_to_menu_btn())
    except Exception as e:
        bot.reply_to(message, f"Ошибка: {esc(str(e))}", parse_mode="HTML", reply_markup=back_to_menu_btn())


# ───────────────────────── Webhook + контроль доступа ─────────────────────────
def is_allowed(update):
    """Пропускаем только обновления от разрешённых ID (/myid доступен всем)."""
    if update.message and update.message.from_user:
        text = update.message.text or ""
        if text.split("@")[0].strip() == "/myid":
            return True
        return update.message.from_user.id in ALLOWED_IDS
    if update.callback_query and update.callback_query.from_user:
        return update.callback_query.from_user.id in ALLOWED_IDS
    return False


@app.route(f'/{BOT_TOKEN}', methods=['POST'])
def webhook():
    if request.headers.get('content-type') != 'application/json':
        return 'Forbidden', 403
    try:
        update = telebot.types.Update.de_json(request.get_data().decode('utf-8'))
        if not is_allowed(update):
            if update.callback_query:
                try:
                    bot.answer_callback_query(update.callback_query.id, "⛔ Нет доступа", show_alert=True)
                except Exception:
                    pass
            return '', 200
        bot.process_new_updates([update])
    except Exception as e:
        print(f"[!] Ошибка обработки update: {e}")
    return '', 200  # всегда 200, чтобы Telegram не слал повторы


@app.route('/')
def index():
    return "Bot is running!"


@app.route('/health')
def health():
    return "OK"


if __name__ == "__main__":
    try:
        init_db()
        print("[i] БД инициализирована")
    except Exception as e:
        print(f"[!] Ошибка БД: {e}")
    bot.remove_webhook()
    bot.set_webhook(url=WEBHOOK_URL)
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
