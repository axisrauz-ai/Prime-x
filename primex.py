import os
import re
import signal
import sqlite3
import tempfile
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import telebot
from telebot import types

TOKEN = "9214320439:AAH2eeqwb3H62ne0fOGVY67BfRbquth2nYA"
OWNER_ID = 6563439963

NARX = {"PS3": 20000, "PS4": 30000, "PS5": 40000}
KUN_BOSHI = 6
YAXLITLASH = 100
TZ = timezone(timedelta(hours=5))

B_START = "🎮 Vaqt ochish"
B_PROD = "🥤 Mahsulot qo'shish"
B_OPEN = "📋 Ochiq hisoblar"
B_LIST = "📊 Ro'yxat"
B_ITEMS = "🛒 Mahsulotlar"
B_ADMINS = "👤 Adminlar"
B_CANCEL = "❌ Bekor qilish"
MENU_TEXTS = {B_START, B_PROD, B_OPEN, B_LIST, B_ITEMS, B_ADMINS, B_CANCEL}

bot = telebot.TeleBot(TOKEN if ":" in TOKEN else "1:test", parse_mode="HTML", threaded=False)

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "primex.db")
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
lock = threading.RLock()

def init_db():
    with lock:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS admins(id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, price INTEGER);
        CREATE TABLE IF NOT EXISTS bills(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            seat TEXT, console TEXT, rate INTEGER,
            start_ts INTEGER, end_ts INTEGER, minutes INTEGER,
            notified INTEGER DEFAULT 0, admin TEXT, admin_id INTEGER,
            created INTEGER, deleted INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS items(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bill_id INTEGER, name TEXT, price INTEGER, qty INTEGER, admin TEXT, ts INTEGER);
        CREATE TABLE IF NOT EXISTS payments(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bill_id INTEGER, amount INTEGER, admin TEXT, ts INTEGER, kind TEXT);
        CREATE INDEX IF NOT EXISTS i_items ON items(bill_id);
        CREATE INDEX IF NOT EXISTS i_pay ON payments(bill_id);
        CREATE INDEX IF NOT EXISTS i_pay_ts ON payments(ts);
        CREATE INDEX IF NOT EXISTS i_bills ON bills(created);
        """)
        if "kind" not in [r["name"] for r in db.execute("PRAGMA table_info(payments)")]:
            db.execute("ALTER TABLE payments ADD COLUMN kind TEXT")
        if "booked" not in [r["name"] for r in db.execute("PRAGMA table_info(bills)")]:
            db.execute("ALTER TABLE bills ADD COLUMN booked INTEGER")
        cols = [r["name"] for r in db.execute("PRAGMA table_info(bills)")]
        if "prev_cost" not in cols:
            db.execute("ALTER TABLE bills ADD COLUMN prev_cost INTEGER DEFAULT 0")
        if "history" not in cols:
            db.execute("ALTER TABLE bills ADD COLUMN history TEXT DEFAULT ''")
        if "paid_qty" not in [r["name"] for r in db.execute("PRAGMA table_info(items)")]:
            db.execute("ALTER TABLE items ADD COLUMN paid_qty INTEGER DEFAULT 0")
        db.commit()


init_db()


def q(sql, args=()):
    with lock:
        return db.execute(sql, args).fetchall()


def q1(sql, args=()):
    rows = q(sql, args)
    return rows[0] if rows else None


def run(sql, args=()):
    with lock:
        cur = db.execute(sql, args)
        db.commit()
        return cur.lastrowid


def now():
    return int(time.time())


def hm(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%H:%M")


def money(n):
    return f"{int(n):,}".replace(",", " ") + " so'm"


def dur(minutes):
    h, m = divmod(int(minutes), 60)
    if h and m:
        return f"{h} soat {m} daqiqa"
    return f"{h} soat" if h else f"{m} daqiqa"


def is_owner(uid):
    return uid == OWNER_ID


def is_admin(uid):
    return is_owner(uid) or q1("SELECT 1 FROM admins WHERE id=?", (uid,)) is not None


def admin_name(user):
    row = q1("SELECT name FROM admins WHERE id=?", (user.id,))
    if row:
        return row["name"]
    return user.first_name or str(user.id)


def time_cost(b):
    if not b["console"]:
        return 0, 0
    if b["minutes"] is not None:
        mins = b["minutes"]
    else:
        end = b["end_ts"] or now()
        mins = max(0, (end - b["start_ts"]) // 60)
    raw = mins * b["rate"]
    cost = -(-raw // (60 * YAXLITLASH)) * YAXLITLASH
    return mins, cost + (dict(b).get("prev_cost") or 0)


def totals(b):
    mins, tcost = time_cost(b)
    items = q1("SELECT COALESCE(SUM(price*qty),0) s FROM items WHERE bill_id=?", (b["id"],))["s"]
    paid = q1("SELECT COALESCE(SUM(amount),0) s FROM payments WHERE bill_id=?", (b["id"],))["s"]
    total = tcost + items
    return mins, tcost, items, total, paid, total - paid


def debts(b):
    mins, tcost, items, total, paid, debt = totals(b)
    by = {r["kind"]: r["s"] for r in
          q("SELECT kind, SUM(amount) s FROM payments WHERE bill_id=? GROUP BY kind", (b["id"],))}
    game = tcost - by.get("vaqt", 0)
    goods = items - by.get("mahsulot", 0)
    old = by.get(None, 0)
    used = min(max(game, 0), old)
    game -= used
    goods -= old - used
    if game < 0:
        goods += game
        game = 0
    if goods < 0:
        game += goods
        goods = 0
    return max(game, 0), max(goods, 0)


def is_running(b):
    return bool(b["console"]) and not b["end_ts"]


def open_bills():
    rows = q("""SELECT b.*,
        (SELECT COALESCE(SUM(price*qty),0) FROM items WHERE bill_id=b.id) AS s_items,
        (SELECT COALESCE(SUM(amount),0) FROM payments WHERE bill_id=b.id) AS s_paid
        FROM bills b WHERE deleted=0 ORDER BY id""")
    return [b for b in rows
            if is_running(b) or time_cost(b)[1] + b["s_items"] - b["s_paid"] != 0]


def find_running(console, seat):
    for b in q("SELECT * FROM bills WHERE deleted=0 AND end_ts IS NULL AND console=?", (console,)):
        if b["seat"].casefold() == seat.casefold():
            return b
    return None


def parse_item(text):
    match = re.fullmatch(r"(.+?)\s+(\d{1,3}(?: \d{3})+|\d{3,7})", text)
    if not match:
        return None
    price = int(match[2].replace(" ", ""))
    return (match[1][:40], price) if 0 < price <= 10_000_000 else None


def safe(func):
    def wrapper(obj):
        try:
            func(obj)
        except Exception:
            traceback.print_exc()
            try:
                bot.send_message(obj.from_user.id,
                                 "⚠️ Xatolik yoki internet uzildi. «📋 Ochiq hisoblar»dan tekshiring, "
                                 "amal yozilmagan bo'lsa qayta bajaring.")
            except Exception:
                traceback.print_exc()
    return wrapper


def get_bill(bid):
    return q1("SELECT * FROM bills WHERE id=? AND deleted=0", (bid,))


def bill_text(b):
    mins, tcost, items, total, paid, debt = totals(b)
    lines = [f"🧾 <b>№{b['id']} — {escape(b['seat'])}</b>"]
    if b["console"]:
        if b["history"]:
            lines.append("🔁 <b>Oldingi joylar:</b>\n" + escape(b["history"].strip(), quote=False))
        lines.append(f"🎮 {b['console']} ({money(b['rate'])}/soat)")
        if b["minutes"] is not None:
            end_plan = b["start_ts"] + b["minutes"] * 60
            lines.append(f"⏰ {hm(b['start_ts'])} → {hm(end_plan)} ({dur(b['minutes'])})")
            if not b["end_ts"] and now() >= end_plan:
                lines.append("🔔 <b>VAQTI TUGAGAN!</b>")
            if b["booked"]:
                lines.append(f"↪️ {dur(b['booked'])} olgan edi, {dur(mins)} o'ynadi")
        else:
            end = hm(b["end_ts"]) if b["end_ts"] else "davom etyapti"
            lines.append(f"⭐ VIP: {hm(b['start_ts'])} → {end} ({dur(mins)})")
        label = "Vaqt puli" if (b["end_ts"] or b["minutes"] is not None) else "Vaqt puli (hozircha)"
        lines.append(f"{label}: {money(tcost)}")
    rows = q("SELECT * FROM items WHERE bill_id=? ORDER BY id", (b["id"],))
    if rows:
        lines.append("\n🥤 <b>Mahsulotlar:</b>")
        for r in rows:
            done = r["qty"] if not debts(b)[1] else min(r["paid_qty"] or 0, r["qty"])
            mark = " ✅" if done == r["qty"] else (f" (✅ {done} ta to'landi)" if done else "")
            lines.append(f"• {escape(r['name'])} × {r['qty']} = {money(r['price'] * r['qty'])} ({hm(r['ts'])}){mark}")
    lines.append(f"\n💰 <b>JAMI: {money(total)}</b>")
    lines.append(f"✅ To'langan: {money(paid)}")
    if debt > 0:
        game, goods = debts(b)
        if b["console"] and rows:
            lines.append("🎮 Vaqt: " + (f"qarz {money(game)}" if game else "to'langan ✅"))
            lines.append("🥤 Mahsulot: " + (f"qarz {money(goods)}" if goods else "to'langan ✅"))
        lines.append(f"❗ <b>Qolgan: {money(debt)}</b>")
    elif debt < 0:
        lines.append(f"↩️ <b>QAYTIM BERISH KERAK: {money(-debt)}</b>")
    lines.append(f"👤 Admin: {escape(b['admin'])}")
    return "\n".join(lines)


def ikb(*rows):
    kb = types.InlineKeyboardMarkup()
    for row in rows:
        kb.row(*[types.InlineKeyboardButton(t, callback_data=d) for t, d in row])
    return kb


def bill_kb(b, uid):
    bid = b["id"]
    debt = totals(b)[5]
    rows = []
    if is_running(b):
        rows.append([("⏹ Vaqtni tugatish", f"stop:{bid}")])
        if b["minutes"]:
            rows.append([("➕ 30 daqiqa", f"ext:{bid}:30"), ("➕ 1 soat", f"ext:{bid}:60")])
        rows.append([("🔁 Boshqa PS ga ko'chirish", f"mv:{bid}")])
    rows.append([("🥤 Mahsulot qo'shish", f"add:{bid}")])
    game, goods = debts(b)
    vip_running = is_running(b) and b["minutes"] is None
    if goods > 0:
        rows.append([(f"🥤 Hamma mahsulot: {money(goods)}", f"pay:{bid}:m:{goods}")])
        rows.append([("🥤 Mahsulotni alohida to'lash", f"ip:{bid}")])
    if game > 0 and not vip_running:
        rows.append([(f"🎮 Vaqt puli: {money(game)}", f"pay:{bid}:v:{game}")])
    if game > 0 and goods > 0 and not vip_running:
        rows.append([(f"💵 Hammasi: {money(debt)}", f"pay:{bid}:h:{debt}")])
    if debt < 0 and not vip_running:
        rows.append([(f"↩️ Qaytim berildi: {money(-debt)}", f"ref:{bid}:{-debt}")])
    if q1("SELECT 1 FROM items WHERE bill_id=?", (bid,)):
        rows.append([("✏️ Mahsulotlarni o'zgartirish", f"edit:{bid}")])
    rows.append([("🔄 Yangilash", f"bill:{bid}")])
    if is_owner(uid):
        rows.append([("🗑 Hisobni o'chirish", f"del:{bid}")])
    return ikb(*rows)


def show_bill(chat_id, bid, uid):
    b = get_bill(bid)
    if not b:
        bot.send_message(chat_id, "Hisob topilmadi.")
        return
    bot.send_message(chat_id, bill_text(b), reply_markup=bill_kb(b, uid))


def main_menu(uid):
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row(B_START, B_PROD)
    kb.row(B_OPEN, B_LIST)
    if is_owner(uid):
        kb.row(B_ITEMS, B_ADMINS)
    kb.row(B_CANCEL)
    return kb


state = {}


@bot.message_handler(commands=["id"])
@safe
def cmd_id(m):
    bot.send_message(m.chat.id, f"Sizning ID: <code>{m.from_user.id}</code>")


def deny(chat_id, uid):
    bot.send_message(chat_id, f"⛔ Sizga ruxsat yo'q.\nSizning ID: <code>{uid}</code>")


@bot.message_handler(commands=["baza"])
@safe
def cmd_backup(m):
    if m.chat.type != "private" or not is_owner(m.from_user.id):
        return
    path = DB_PATH + ".nusxa"
    with lock:
        copy = sqlite3.connect(path)
        db.backup(copy)
        copy.close()
    with open(path, "rb") as f:
        bot.send_document(m.chat.id, f, visible_file_name=f"primex_{datetime.now(TZ):%Y%m%d_%H%M}.db")
    os.remove(path)


@bot.message_handler(commands=["start"])
@safe
def cmd_start(m):
    uid = m.from_user.id
    if m.chat.type != "private":
        return
    if not is_admin(uid):
        return deny(m.chat.id, uid)
    state.pop(uid, None)
    bot.send_message(m.chat.id, "👑 <b>Prime X Admin</b>\nKerakli bo'limni tanlang:",
                     reply_markup=main_menu(uid))


@bot.message_handler(content_types=["text"])
@safe
def on_text(m):
    uid, cid, text = m.from_user.id, m.chat.id, m.text.strip()
    if m.chat.type != "private":
        return
    if not is_admin(uid):
        return deny(cid, uid)

    if text in MENU_TEXTS:
        state.pop(uid, None)
        if text == B_CANCEL:
            bot.send_message(cid, "Bekor qilindi.", reply_markup=main_menu(uid))
        elif text == B_START:
            bot.send_message(cid, "Qaysi konsol?", reply_markup=ikb(
                *[[(f"{c} — {money(p)}", f"con:{c}")] for c, p in NARX.items()]))
        elif text == B_PROD:
            choose_bill(cid)
        elif text == B_OPEN:
            show_open(cid)
        elif text == B_LIST:
            bot.send_message(cid, "Qaysi ro'yxat?", reply_markup=ikb(
                [("Bugun", "rep:0"), ("Kecha", "rep:1")],
                [("Oxirgi 7 kun", "rep:7")],
                [("🔍 Bugungi hisobni ochish", "today:0")]))
        elif text == B_ITEMS and is_owner(uid):
            show_products(cid)
        elif text == B_ADMINS and is_owner(uid):
            show_admins(cid)
        return

    st = state.get(uid)
    if not st:
        bot.send_message(cid, "Menyudan tanlang 👇", reply_markup=main_menu(uid))
        return
    step = st["step"]

    if step == "seat":
        st["seat"] = text[:40]
        st["step"] = None
        bot.send_message(cid, "Vaqt turini tanlang:", reply_markup=ikb(
            [("⭐ VIP (chiqqanda hisoblanadi)", "mode:0")],
            [("30 daqiqa", "mode:30"), ("1 soat", "mode:60")],
            [("2 soat", "mode:120"), ("3 soat", "mode:180")],
            [("✏️ Boshqa vaqt", "mode:x")]))

    elif step == "minutes":
        if not text.isdecimal() or not 1 <= int(text) <= 1440:
            bot.send_message(cid, "Faqat daqiqada yozing. Masalan: 90")
            return
        st["minutes"] = int(text)
        ask_start(cid, st)

    elif step == "start_time":
        match = re.fullmatch(r"(\d{1,2})[:.\s](\d{2})", text)
        if not match or int(match[1]) > 23 or int(match[2]) > 59:
            bot.send_message(cid, "Vaqtni shunday yozing: 15:00")
            return
        current = datetime.now(TZ)
        start = current.replace(hour=int(match[1]), minute=int(match[2]), second=0, microsecond=0)
        if start > current:
            start -= timedelta(days=1)
        if current - start > timedelta(hours=12):
            bot.send_message(cid, "Bu vaqt noto'g'ri ko'rinadi (kelajak yoki 12 soatdan eski). Qayta yozing:")
            return
        create_session(cid, m.from_user, int(start.timestamp()))

    elif step == "move_seat":
        state.pop(uid, None)
        move_time(cid, m.from_user, st["bill"], st["console"], text[:40])

    elif step == "new_seat":
        bid = run("INSERT INTO bills(seat,admin,admin_id,created) VALUES(?,?,?,?)",
                  (text[:40], admin_name(m.from_user), uid, now()))
        state.pop(uid, None)
        choose_product(cid, bid)

    elif step == "custom_item":
        item = parse_item(text)
        if not item:
            bot.send_message(cid, "Nomi va 1 donasining narxini yozing. Masalan: Chips 8000")
            return
        st.update(step=None, name=item[0], price=item[1])
        ask_qty(cid, st)

    elif step == "qty":
        if not text.isdecimal() or not 1 <= int(text) <= 100:
            bot.send_message(cid, "Sonini yozing (1-100):")
            return
        add_item(cid, m.from_user, int(text))

    elif step == "new_product" and is_owner(uid):
        item = parse_item(text)
        if not item:
            bot.send_message(cid, "Shunday yozing: Cola 0.25 6000")
            return
        run("INSERT INTO products(name,price) VALUES(?,?)", item)
        state.pop(uid, None)
        bot.send_message(cid, f"✅ Qo'shildi: {escape(item[0])} — {money(item[1])}")
        show_products(cid)

    elif step == "new_admin" and is_owner(uid):
        parts = text.split(maxsplit=1)
        if not parts[0].isdecimal() or not 5 <= len(parts[0]) <= 15:
            bot.send_message(cid, "Shunday yozing: 123456789 Ali")
            return
        name = parts[1][:30] if len(parts) > 1 else parts[0]
        run("INSERT OR REPLACE INTO admins(id,name) VALUES(?,?)", (int(parts[0]), name))
        state.pop(uid, None)
        bot.send_message(cid, f"✅ {escape(name)} admin qilindi. U botga /start bossin.")
        show_admins(cid)

    else:
        bot.send_message(cid, "Yuqoridagi tugmalardan birini bosing yoki ❌ Bekor qilish.")


def ask_start(cid, st):
    st["step"] = None
    bot.send_message(cid, "Qachon kirdi?", reply_markup=ikb(
        [("▶️ Hozir", "go:now")], [("🕒 Boshqa vaqt yozaman", "go:x")]))


def create_session(cid, user, start_ts):
    st = state.pop(user.id)
    busy = find_running(st["console"], st["seat"])
    if busy:
        bot.send_message(cid, "⚠️ Bu joyda vaqt allaqachon ochiq. Avval uni tugating.")
        show_bill(cid, busy["id"], user.id)
        return
    bid = run("""INSERT INTO bills(seat,console,rate,start_ts,minutes,admin,admin_id,created)
                 VALUES(?,?,?,?,?,?,?,?)""",
              (st["seat"], st["console"], NARX[st["console"]], start_ts, st["minutes"],
               admin_name(user), user.id, now()))
    bot.send_message(cid, "✅ Vaqt ochildi. Pul oldindan berilsa «🎮 Vaqt puli» tugmasini bosing.")
    show_bill(cid, bid, user.id)


def choose_bill(cid):
    rows = [[(f"№{b['id']} {b['seat']}" + (f" • {b['console']}" if b["console"] else ""), f"add:{b['id']}")]
            for b in open_bills()[-90:]]
    rows.append([("➕ Yangi ism / joy", "newseat")])
    bot.send_message(cid, "Kimga qo'shamiz?", reply_markup=ikb(*rows))


def choose_product(cid, bid):
    b = get_bill(bid)
    if not b:
        bot.send_message(cid, "Hisob topilmadi.")
        return
    rows = [[(f"{p['name']} — {money(p['price'])}", f"prod:{bid}:{p['id']}")]
            for p in q("SELECT * FROM products ORDER BY name")]
    rows.append([("✏️ Boshqa mahsulot", f"custom:{bid}")])
    bot.send_message(cid, f"<b>{escape(b['seat'])}</b> nima oldi?", reply_markup=ikb(*rows))


def ask_qty(cid, st):
    st["step"] = "qty"
    bot.send_message(cid, "Nechta? Tugmani bosing yoki sonini yozing:", reply_markup=ikb(
        [("1", "qty:1"), ("2", "qty:2"), ("3", "qty:3"), ("4", "qty:4")]))


def add_item(cid, user, qty):
    st = state.pop(user.id)
    if not get_bill(st["bill"]):
        bot.send_message(cid, "Hisob topilmadi.")
        return
    if not debts(get_bill(st["bill"]))[1]:
        run("UPDATE items SET paid_qty=qty WHERE bill_id=?", (st["bill"],))
    same = q1("SELECT id FROM items WHERE bill_id=? AND name=? AND price=?",
              (st["bill"], st["name"], st["price"]))
    if same:
        run("UPDATE items SET qty=qty+? WHERE id=?", (qty, same["id"]))
    else:
        run("INSERT INTO items(bill_id,name,price,qty,admin,ts) VALUES(?,?,?,?,?,?)",
            (st["bill"], st["name"], st["price"], qty, admin_name(user), now()))
    bot.send_message(cid, "✅ Ro'yxatga qo'shildi.")
    show_bill(cid, st["bill"], user.id)


def show_editor(cid, bid, message_id=None):
    b = get_bill(bid)
    if not b:
        bot.send_message(cid, "Hisob topilmadi.")
        return
    items = q("SELECT * FROM items WHERE bill_id=? ORDER BY id", (bid,))
    lines = [f"✏️ <b>№{bid} {escape(b['seat'])}</b> — mahsulotlar", "➖ kamaytirish, ➕ ko'paytirish, 🗑 o'chirish"]
    rows = []
    for r in items:
        lines.append(f"• {escape(r['name'])} × {r['qty']} = {money(r['price'] * r['qty'])}")
        rows.append([(f"{r['name']} × {r['qty']}", "noop:0")])
        rows.append([("➖", f"qm:{r['id']}"), ("➕", f"qp:{r['id']}"), ("🗑", f"qd:{r['id']}")])
    if not items:
        lines.append("Mahsulot yo'q.")
    lines.append(f"\n🥤 Jami mahsulot: {money(totals(b)[2])}")
    rows.append([("➕ Boshqa mahsulot qo'shish", f"add:{bid}")])
    rows.append([("✅ Tayyor", f"bill:{bid}")])
    text, kb = "\n".join(lines), ikb(*rows)
    if message_id:
        try:
            bot.edit_message_text(text, cid, message_id, reply_markup=kb)
            return
        except Exception as e:
            print("Edit:", e)
    bot.send_message(cid, text, reply_markup=kb)


def change_item(cid, user, cmd, item_id, message_id):
    r = q1("SELECT i.*, b.seat FROM items i JOIN bills b ON b.id=i.bill_id WHERE i.id=? AND b.deleted=0",
           (item_id,))
    if not r:
        bot.send_message(cid, "Bu mahsulot allaqachon o'chirilgan.")
        return
    if cmd == "qp":
        run("UPDATE items SET qty=qty+1 WHERE id=?", (item_id,))
    else:
        removed = r["qty"] if cmd == "qd" else 1
        if removed >= r["qty"]:
            run("DELETE FROM items WHERE id=?", (item_id,))
        else:
            run("UPDATE items SET qty=qty-1, paid_qty=MIN(COALESCE(paid_qty,0), qty-1) WHERE id=?", (item_id,))
        if not is_owner(user.id):
            try:
                bot.send_message(OWNER_ID, f"ℹ️ {escape(admin_name(user))} №{r['bill_id']} "
                                 f"{escape(r['seat'])} hisobidan {removed} ta {escape(r['name'])} o'chirdi.")
            except Exception as e:
                print("Owner xabari:", e)
    show_editor(cid, r["bill_id"], message_id)


def stop_time(cid, uid, bid):
    b = get_bill(bid)
    if b and is_running(b):
        used = max(0, (now() - b["start_ts"]) // 60)
        if b["minutes"] is not None and used < b["minutes"]:
            _, _, items, _, paid, _ = totals(b)
            rows, lines = [], [f"⚠️ <b>{escape(b['seat'])}</b> vaqtidan oldin chiqyapti.",
                               f"Olgan: {dur(b['minutes'])}, o'ynadi: {dur(used)}",
                               f"To'lagan: {money(paid)}", ""]
            for title, mins, data in ((f"O'ynaganiga ({dur(used)})", used, f"early:{bid}:{used}"),
                                      (f"To'liq ({dur(b['minutes'])})", b["minutes"], f"full:{bid}")):
                cost = time_cost(dict(b, minutes=mins))[1]
                diff = paid - cost - items
                result = (f"qaytim {money(diff)}" if diff > 0 else
                          f"yana to'laydi {money(-diff)}" if diff < 0 else "hisob teng")
                extra = f" + mahsulot {money(items)}" if items else ""
                lines.append(f"<b>{title}:</b> vaqt {money(cost)}{extra} → {result}")
                rows.append([(f"{title}: {result}", data)])
            rows.append([("◀️ Davom etsin", f"bill:{bid}")])
            bot.send_message(cid, "\n".join(lines), reply_markup=ikb(*rows))
            return
        run("UPDATE bills SET end_ts=? WHERE id=?", (now(), bid))
    show_bill(cid, bid, uid)


def show_item_pay(cid, bid, message_id=None):
    b = get_bill(bid)
    if not b:
        bot.send_message(cid, "Hisob topilmadi.")
        return
    goods = debts(b)[1]
    lines = [f"🥤 <b>№{bid} {escape(b['seat'])}</b> — nimaga pul berdi?"]
    rows = []
    for r in q("SELECT * FROM items WHERE bill_id=? ORDER BY id", (bid,)):
        done = min(r["paid_qty"] or 0, r["qty"])
        left = r["qty"] - done
        if not goods or not left:
            lines.append(f"✅ {escape(r['name'])} × {r['qty']} — to'langan")
            continue
        lines.append(f"❗ {escape(r['name'])} — {left} ta to'lanmagan ({money(r['price'])} dan)")
        one = min(r["price"], goods)
        rows.append([(f"{r['name']}: 1 ta — {money(one)}", f"ipay:{r['id']}:{done}:1")])
        if left > 1:
            many = min(r["price"] * left, goods)
            rows.append([(f"{r['name']}: {left} ta — {money(many)}", f"ipay:{r['id']}:{done}:{left}")])
    lines.append(f"\nMahsulotdan qarz: <b>{money(goods)}</b>")
    rows.append([("✅ Tayyor", f"bill:{bid}")])
    text, kb = "\n".join(lines), ikb(*rows)
    if message_id:
        try:
            bot.edit_message_text(text, cid, message_id, reply_markup=kb)
            return
        except Exception as e:
            print("Edit:", e)
    bot.send_message(cid, text, reply_markup=kb)


def pay_item(cid, user, item_id, seen, count, message_id):
    with lock:
        r = q1("SELECT * FROM items WHERE id=?", (item_id,))
        b = get_bill(r["bill_id"]) if r else None
        if not b:
            bot.send_message(cid, "Bu mahsulot o'chirilgan.")
            return
        done = min(r["paid_qty"] or 0, r["qty"])
        goods = debts(b)[1]
        amount = 0
        if done == seen and 0 < count <= r["qty"] - done:
            amount = min(r["price"] * count, goods)
        if amount > 0:
            run("UPDATE items SET paid_qty=? WHERE id=?", (done + count, item_id))
            run("INSERT INTO payments(bill_id,amount,admin,ts,kind) VALUES(?,?,?,?,?)",
                (b["id"], amount, admin_name(user), now(), "mahsulot"))
    if amount > 0:
        bot.send_message(cid, f"✅ {escape(r['name'])} × {count}: {money(amount)} qabul qilindi.")
    show_item_pay(cid, b["id"], message_id)


def move_time(cid, user, bid, console, seat):
    with lock:
        b = get_bill(bid)
        if not b or not is_running(b) or console not in NARX:
            bot.send_message(cid, "Bu vaqt allaqachon tugatilgan.")
            return
        seat = seat or b["seat"]
        busy = find_running(console, seat)
        if busy and busy["id"] != bid:
            bot.send_message(cid, f"⚠️ {console} da «{escape(seat)}» band. Boshqa joy tanlang.")
            return
        if console == b["console"] and seat == b["seat"]:
            bot.send_message(cid, "Joy o'zgarmadi.")
            return
        moment = now()
        used = max(0, (moment - b["start_ts"]) // 60)
        rest = None
        if b["minutes"] is not None:
            if used < b["minutes"]:
                rest = b["minutes"] - used
            else:
                used = b["minutes"]
        segment = time_cost(dict(b, minutes=used, prev_cost=0))[1]
        line = (f"{b['console']} «{b['seat']}»: {hm(b['start_ts'])}–{hm(b['start_ts'] + used * 60)} "
                f"({dur(used)}) = {money(segment)}\n")
        run("""UPDATE bills SET console=?, rate=?, seat=?, start_ts=?, minutes=?, notified=0,
               prev_cost=COALESCE(prev_cost,0)+?, history=COALESCE(history,'')||? WHERE id=?""",
            (console, NARX[console], seat, moment, rest, segment, line, bid))
    note = f"qolgan {dur(rest)} yangi narxda" if rest else "VIP (chiqqanda hisoblanadi)"
    bot.send_message(cid, f"🔁 Ko'chirildi: {console}, {note}.")
    show_bill(cid, bid, user.id)


def show_open(cid, page=0):
    bills = open_bills()
    if not bills:
        bot.send_message(cid, "Ochiq hisob yo'q ✅")
        return
    rows = []
    pages = (len(bills) - 1) // 40 + 1
    page = max(0, min(page, pages - 1))
    for b in bills[page * 40:(page + 1) * 40]:
        debt = totals(b)[5]
        if is_running(b):
            icon = "🟢"
            if b["minutes"] and now() >= b["start_ts"] + b["minutes"] * 60:
                icon = "🔔"
        else:
            icon = "💸"
        if debt < 0 and not is_running(b):
            icon = "↩️"
        amount = f"qaytim {money(-debt)}" if debt < 0 else money(debt)
        rows.append([(f"{icon} {b['seat']} • {b['console'] or 'mahsulot'} • {amount}",
                      f"bill:{b['id']}")])
    nav = []
    if page > 0:
        nav.append(("⬅️ Oldingi", f"open:{page - 1}"))
    if page < pages - 1:
        nav.append(("Keyingi ➡️", f"open:{page + 1}"))
    if nav:
        rows.append(nav)
    bot.send_message(cid, f"🟢 o'ynayapti  🔔 vaqti tugagan  💸 pul bermagan  ↩️ qaytim\nJami: {len(bills)} ta",
                     reply_markup=ikb(*rows))


def day_range(offset):
    d = datetime.now(TZ) - timedelta(hours=KUN_BOSHI)
    start = d.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=KUN_BOSHI)
    if offset == 7:
        return int((start - timedelta(days=6)).timestamp()), int((start + timedelta(days=1)).timestamp())
    start -= timedelta(days=offset)
    return int(start.timestamp()), int((start + timedelta(days=1)).timestamp())


def send_long(cid, blocks):
    chunk = ""
    for block in blocks:
        if len(chunk) + len(block) > 3800 and chunk:
            bot.send_message(cid, chunk)
            chunk = ""
        chunk += block + "\n\n"
    if chunk:
        bot.send_message(cid, chunk)


def report(cid, offset):
    a, z = day_range(offset)
    bills = q("SELECT * FROM bills WHERE deleted=0 AND created>=? AND created<? ORDER BY id", (a, z))
    received = q1("""SELECT COALESCE(SUM(p.amount),0) s FROM payments p JOIN bills b ON b.id=p.bill_id
                     WHERE b.deleted=0 AND p.ts>=? AND p.ts<?""", (a, z))["s"]
    blocks, game, goods, debts = [], 0, 0, 0
    for b in bills:
        mins, tcost, items, total, paid, debt = totals(b)
        game += tcost
        goods += items
        debts += max(debt, 0)
        head = f"<b>№{b['id']} {escape(b['seat'])}</b> ({datetime.fromtimestamp(b['created'], TZ):%d.%m %H:%M})"
        if b["console"]:
            end = b["end_ts"]
            if b["minutes"] is not None:
                end = b["start_ts"] + b["minutes"] * 60
            if b["history"]:
                head += "\n🔁 " + escape(b["history"].strip(), quote=False).replace("\n", "\n🔁 ")
            here = tcost - (b["prev_cost"] or 0)
            head += f"\n🎮 {b['console']}: {hm(b['start_ts'])}–{hm(end) if end else '...'} = {money(here)}"
        for r in q("SELECT * FROM items WHERE bill_id=? ORDER BY id", (b["id"],)):
            head += f"\n🥤 {escape(r['name'])} × {r['qty']} = {money(r['price'] * r['qty'])}"
        status = "✅ to'langan" if debt <= 0 else f"❗ qarz {money(debt)}"
        if debt < 0:
            status = f"↩️ qaytim berilmagan {money(-debt)}"
        if is_running(b):
            status = "🟢 o'ynayapti" if not debt <= 0 else "🟢 o'ynayapti, to'langan"
        head += f"\nJami: {money(total)} — {status}\n👤 {escape(b['admin'])}"
        blocks.append(head)
    title = {0: "Bugun", 1: "Kecha", 7: "Oxirgi 7 kun"}[offset]
    blocks.append(f"📊 <b>{title}: {len(bills)} ta hisob</b>\n"
                  f"🎮 O'yin: {money(game)}\n🥤 Mahsulot: {money(goods)}\n"
                  f"💵 Qo'lga tushgan pul: {money(received)}\n❗ Qarz: {money(debts)}")
    send_long(cid, blocks)


def show_products(cid):
    rows = [[(f"🗑 {p['name']} — {money(p['price'])}", f"delprod:{p['id']}")]
            for p in q("SELECT * FROM products ORDER BY name")]
    rows.append([("➕ Mahsulot qo'shish", "newprod")])
    bot.send_message(cid, "🛒 Mahsulotlar (o'chirish uchun bosing):", reply_markup=ikb(*rows))


def show_admins(cid):
    rows = [[(f"🗑 {a['name']} ({a['id']})", f"deladm:{a['id']}")] for a in q("SELECT * FROM admins")]
    rows.append([("➕ Admin qo'shish", "newadm")])
    bot.send_message(cid, "👤 Adminlar (chiqarib tashlash uchun bosing):", reply_markup=ikb(*rows))


BACKUP_MARK = "PRIMEX_BAZA"
save_lock = threading.RLock()
backup = {"msg_id": None, "saved": 0, "force": False}


def snapshot(folder):
    path = os.path.join(folder, "primex.db")
    with lock:
        changes = db.total_changes
        copy = sqlite3.connect(path)
        db.backup(copy)
        copy.close()
    return path, changes


def load_db(data):
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "new.db")
        with open(path, "wb") as f:
            f.write(data)
        src = sqlite3.connect(path)
        try:
            tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"admins", "products", "bills", "items", "payments"} <= tables:
                raise ValueError("Bu Prime X bazasi emas")
            with lock:
                db.commit()
                src.backup(db)
                init_db()
        finally:
            src.close()


def save_to_telegram():
    with save_lock:
        if db.total_changes == backup["saved"] and not backup["force"]:
            return
        caption = f"{BACKUP_MARK} {datetime.now(TZ):%d.%m.%Y %H:%M}\nBu xabarni o'chirmang va pindan olmang!"
        with tempfile.TemporaryDirectory() as folder:
            path, changes = snapshot(folder)
            if backup["msg_id"]:
                try:
                    with open(path, "rb") as f:
                        bot.edit_message_media(types.InputMediaDocument(f, caption=caption),
                                               chat_id=OWNER_ID, message_id=backup["msg_id"])
                except Exception as e:
                    if "message to edit not found" not in str(e):
                        raise
                    backup["msg_id"] = None
            if not backup["msg_id"]:
                with open(path, "rb") as f:
                    msg = bot.send_document(OWNER_ID, f, caption=caption, disable_notification=True)
                bot.pin_chat_message(OWNER_ID, msg.message_id, disable_notification=True)
                backup["msg_id"] = msg.message_id
        backup.update(saved=changes, force=False)


def restore_from_telegram():
    try:
        chat = bot.get_chat(OWNER_ID)
    except Exception as e:
        if "chat not found" in str(e):
            return
        raise
    msg = chat.pinned_message
    if not msg or not msg.document or not (msg.caption or "").startswith(BACKUP_MARK):
        print("Saqlangan baza topilmadi, yangi baza.")
        return
    load_db(bot.download_file(bot.get_file(msg.document.file_id).file_path))
    backup.update(msg_id=msg.message_id, saved=db.total_changes)
    print("Baza Telegramdan tiklandi ✅")


def backup_loop():
    while True:
        time.sleep(10)
        try:
            save_to_telegram()
        except Exception as e:
            print("Saqlashda xato:", e)


class Ping(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        self.do_HEAD()
        self.wfile.write(b"OK")

    def log_message(self, *args):
        pass


def web_server():
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", 10000))), Ping).serve_forever()


def shutdown(*args):
    try:
        save_to_telegram()
    finally:
        os._exit(0)


@bot.message_handler(content_types=["document"])
@safe
def on_document(m):
    if m.chat.type != "private" or not is_owner(m.from_user.id):
        return
    if (m.caption or "").strip() != "/tiklash":
        bot.send_message(m.chat.id, "Bazani tiklash uchun .db faylni «/tiklash» izohi bilan yuboring.")
        return
    try:
        load_db(bot.download_file(bot.get_file(m.document.file_id).file_path))
    except (ValueError, sqlite3.DatabaseError):
        bot.send_message(m.chat.id, "❌ Bu fayl Prime X bazasi emas.")
        return
    state.clear()
    backup["force"] = True
    bot.send_message(m.chat.id, "✅ Baza tiklandi.")


@bot.callback_query_handler(func=lambda c: True)
@safe
def on_button(c):
    uid, cid = c.from_user.id, c.message.chat.id
    if not is_admin(uid):
        bot.answer_callback_query(c.id, "⛔ Ruxsat yo'q", show_alert=True)
        return
    try:
        bot.answer_callback_query(c.id)
    except Exception as e:
        print("Callback:", e)
    cmd, *args = c.data.split(":")
    st = state.get(uid, {})
    if ((cmd == "mode" and "seat" not in st) or (cmd == "go" and "minutes" not in st)
            or (cmd == "qty" and st.get("step") != "qty")):
        bot.send_message(cid, "Bu tugma eskirgan. Menyudan qaytadan boshlang.")
        return

    if cmd == "con":
        state[uid] = {"step": "seat", "console": args[0]}
        bot.send_message(cid, f"{args[0]}: ism yoki joy raqamini yozing (masalan: 12 yoki Ali):")
    elif cmd == "mode":
        if args[0] == "x":
            st["step"] = "minutes"
            bot.send_message(cid, "Necha daqiqa? (masalan: 90)")
        else:
            st["minutes"] = int(args[0]) or None
            ask_start(cid, st)
    elif cmd == "go":
        if args[0] == "now":
            create_session(cid, c.from_user, now())
        else:
            st["step"] = "start_time"
            bot.send_message(cid, "Kirgan vaqtini yozing (masalan: 15:00):")
    elif cmd == "mv":
        b = get_bill(int(args[0]))
        if b and is_running(b):
            state.pop(uid, None)
            rows = [[(f"{c} — {money(p)}/soat", f"mvc:{b['id']}:{c}")] for c, p in NARX.items()]
            rows.append([("◀️ Orqaga", f"bill:{b['id']}")])
            bot.send_message(cid, f"<b>{escape(b['seat'])}</b> qaysi PS ga o'tadi?", reply_markup=ikb(*rows))
        else:
            show_bill(cid, int(args[0]), uid)
    elif cmd == "mvc":
        b = get_bill(int(args[0]))
        if b and is_running(b):
            state[uid] = {"step": "move_seat", "bill": b["id"], "console": args[1]}
            bot.send_message(cid, f"{args[1]}: yangi joy raqamini yozing yoki tugmani bosing.",
                             reply_markup=ikb([(f"«{b['seat']}» nomi qolsin", f"mvk:{b['id']}:{args[1]}")]))
    elif cmd == "mvk":
        if st.get("step") == "move_seat" and st["bill"] == int(args[0]) and st["console"] == args[1]:
            state.pop(uid, None)
            move_time(cid, c.from_user, int(args[0]), args[1], None)
        else:
            bot.send_message(cid, "Bu tugma eskirgan. Hisobdan qaytadan ko'chiring.")
    elif cmd == "ip":
        show_item_pay(cid, int(args[0]))
    elif cmd == "ipay":
        pay_item(cid, c.from_user, int(args[0]), int(args[1]), int(args[2]), c.message.message_id)
    elif cmd == "open":
        show_open(cid, int(args[0]))
    elif cmd == "bill":
        show_bill(cid, int(args[0]), uid)
    elif cmd == "stop":
        stop_time(cid, uid, int(args[0]))
    elif cmd in ("early", "full"):
        b = get_bill(int(args[0]))
        if b and is_running(b) and b["minutes"] is not None:
            if cmd == "early":
                used = int(args[1])
                run("UPDATE bills SET booked=minutes, minutes=?, end_ts=? WHERE id=?",
                    (used, b["start_ts"] + used * 60, b["id"]))
            else:
                run("UPDATE bills SET end_ts=? WHERE id=?", (now(), b["id"]))
        show_bill(cid, int(args[0]), uid)
    elif cmd == "ref":
        b = get_bill(int(args[0]))
        if b:
            mins, tcost, items, total, paid, debt = totals(b)
            back = -debt
            if back > 0 and back == int(args[1]) and not (is_running(b) and b["minutes"] is None):
                v = q1("SELECT COALESCE(SUM(amount),0) s FROM payments WHERE bill_id=? AND kind='vaqt'",
                       (b["id"],))["s"]
                from_time = min(back, max(v - tcost, 0))
                for kind, value in (("vaqt", from_time), ("mahsulot", back - from_time)):
                    if value > 0:
                        run("INSERT INTO payments(bill_id,amount,admin,ts,kind) VALUES(?,?,?,?,?)",
                            (b["id"], -value, admin_name(c.from_user), now(), kind))
                bot.send_message(cid, f"✅ {money(back)} qaytim berildi deb yozildi.")
        show_bill(cid, int(args[0]), uid)
    elif cmd == "edit":
        show_editor(cid, int(args[0]))
    elif cmd in ("qp", "qm", "qd"):
        change_item(cid, c.from_user, cmd, int(args[0]), c.message.message_id)
    elif cmd == "today":
        a, z = day_range(0)
        rows = [[(f"№{b['id']} {b['seat']} • {b['console'] or 'mahsulot'}", f"bill:{b['id']}")]
                for b in q("SELECT * FROM bills WHERE deleted=0 AND created>=? AND created<? "
                           "ORDER BY id DESC LIMIT 90", (a, z))]
        if rows:
            bot.send_message(cid, "Qaysi hisob?", reply_markup=ikb(*rows))
        else:
            bot.send_message(cid, "Bugun hisob yo'q.")
    elif cmd == "noop":
        pass
    elif cmd == "ext":
        b = get_bill(int(args[0]))
        if b and is_running(b) and b["minutes"]:
            run("UPDATE bills SET minutes=minutes+?, notified=0 WHERE id=?", (int(args[1]), b["id"]))
        show_bill(cid, int(args[0]), uid)
    elif cmd == "pay":
        b = get_bill(int(args[0]))
        if b and len(args) == 3:
            game, goods = debts(b)
            if is_running(b) and b["minutes"] is None:
                game = 0
            parts = {"m": [("mahsulot", goods)], "v": [("vaqt", game)],
                     "h": [("vaqt", game), ("mahsulot", goods)]}[args[1]]
            amount = sum(x for _, x in parts)
            if amount > 0 and amount == int(args[2]):
                for kind, value in parts:
                    if value > 0:
                        run("INSERT INTO payments(bill_id,amount,admin,ts,kind) VALUES(?,?,?,?,?)",
                            (b["id"], value, admin_name(c.from_user), now(), kind))
                if args[1] in ("m", "h"):
                    run("UPDATE items SET paid_qty=qty WHERE bill_id=?", (b["id"],))
                bot.send_message(cid, f"✅ {money(amount)} qabul qilindi.")
            else:
                bot.send_message(cid, "Summa o'zgargan yoki to'lab bo'lingan. Yangi hisob:")
        show_bill(cid, int(args[0]), uid)
    elif cmd == "add":
        choose_product(cid, int(args[0]))
    elif cmd == "newseat":
        state[uid] = {"step": "new_seat"}
        bot.send_message(cid, "Ism yoki kompyuter/joy raqamini yozing:")
    elif cmd == "prod":
        p = q1("SELECT * FROM products WHERE id=?", (int(args[1]),))
        if p:
            state[uid] = {"step": "qty", "bill": int(args[0]), "name": p["name"], "price": p["price"]}
            ask_qty(cid, state[uid])
    elif cmd == "custom":
        state[uid] = {"step": "custom_item", "bill": int(args[0])}
        bot.send_message(cid, "Nomi va narxini yozing (masalan: Chips 8000):")
    elif cmd == "qty":
        add_item(cid, c.from_user, int(args[0]))
    elif cmd == "rep":
        report(cid, int(args[0]))

    elif not is_owner(uid):
        return
    elif cmd == "del":
        bot.send_message(cid, f"№{args[0]} hisob o'chirilsinmi?",
                         reply_markup=ikb([("Ha, o'chirish", f"delyes:{args[0]}")]))
    elif cmd == "delyes":
        run("UPDATE bills SET deleted=1 WHERE id=?", (int(args[0]),))
        bot.send_message(cid, "🗑 O'chirildi.")
    elif cmd == "newprod":
        state[uid] = {"step": "new_product"}
        bot.send_message(cid, "Nomi va narxini yozing (masalan: Cola 0.25 6000):")
    elif cmd == "delprod":
        run("DELETE FROM products WHERE id=?", (int(args[0]),))
        show_products(cid)
    elif cmd == "newadm":
        state[uid] = {"step": "new_admin"}
        bot.send_message(cid, "Admin ID va ismini yozing (masalan: 123456789 Ali).\n"
                              "ID ni bilish uchun u botga /id yozsin.")
    elif cmd == "deladm":
        run("DELETE FROM admins WHERE id=?", (int(args[0]),))
        state.pop(int(args[0]), None)
        show_admins(cid)


def check_expired():
    rows = q("""SELECT * FROM bills WHERE deleted=0 AND end_ts IS NULL AND minutes IS NOT NULL
                AND notified=0 AND start_ts + minutes*60 <= ?""", (now(),))
    for b in rows:
        targets = {OWNER_ID}
        if is_admin(b["admin_id"]):
            targets.add(b["admin_id"])
        sent = False
        for t in targets:
            try:
                bot.send_message(t, f"🔔 <b>{escape(b['seat'])}</b> ({b['console']}) vaqti tugadi!",
                                 reply_markup=ikb([("Hisobni ochish", f"bill:{b['id']}")]))
                sent = True
            except Exception as e:
                print("Eslatma yuborilmadi:", e)
        if sent:
            run("UPDATE bills SET notified=1 WHERE id=?", (b["id"],))


def reminder_loop():
    while True:
        try:
            check_expired()
        except Exception as e:
            print("Xato:", e)
        time.sleep(20)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, shutdown)
    threading.Thread(target=web_server, daemon=True).start()
    while True:
        try:
            restore_from_telegram()
            break
        except Exception as e:
            print("Bazani tiklab bo'lmadi, qayta urinaman:", e)
            time.sleep(10)
    threading.Thread(target=backup_loop, daemon=True).start()
    threading.Thread(target=reminder_loop, daemon=True).start()
    print("Prime X Admin ishga tushdi ✅")
    bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)
