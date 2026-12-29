import hashlib
import hmac
import io
import json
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
from urllib.parse import parse_qsl

import telebot
from telebot import types

TOKEN = "9214320439:AAH2eeqwb3H62ne0fOGVY67BfRbquth2nYA"
OWNER_ID = 6563439963

NARX = {"PS3": 20000, "PS4": 30000, "PS5": 40000}
KUN_BOSHI = 0
YAXLITLASH = 100
TZ = timezone(timedelta(hours=5))
APP_URL = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
APP_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.html")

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


def init_meta():
    with lock:
        db.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
        db.commit()


init_meta()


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


def find_running(console, seat):
    for b in q("SELECT * FROM bills WHERE deleted=0 AND end_ts IS NULL AND console=?", (console,)):
        if b["seat"].casefold() == seat.casefold():
            return b
    return None


def get_bill(bid):
    return q1("SELECT * FROM bills WHERE id=? AND deleted=0", (bid,))


def day_range(offset):
    d = datetime.now(TZ) - timedelta(hours=KUN_BOSHI)
    start = d.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=KUN_BOSHI)
    if offset == 7:
        return int((start - timedelta(days=6)).timestamp()), int((start + timedelta(days=1)).timestamp())
    start -= timedelta(days=offset)
    return int(start.timestamp()), int((start + timedelta(days=1)).timestamp())


class Fail(Exception):
    pass


def check_init(init):
    """Telegram yuborgan ma'lumot haqiqiyligini tekshiradi."""
    data = dict(parse_qsl(init or "", keep_blank_values=True))
    given = data.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    good = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not given or not hmac.compare_digest(good, given):
        raise Fail("Ilovani bot orqali qayta oching.")
    if time.time() - int(data.get("auth_date", 0)) > 86400:
        raise Fail("Sessiya eskirdi. Ilovani yopib, qayta oching.")
    return json.loads(data["user"])


def bill_view(b):
    mins, tcost, items_sum, total, paid, debt = totals(b)
    game, goods = debts(b)
    items = [{"id": r["id"], "name": r["name"], "price": r["price"], "qty": r["qty"], "paid_qty": r["paid_qty"] or 0}
             for r in q("SELECT * FROM items WHERE bill_id=? ORDER BY id", (b["id"],))]
    return {"id": b["id"], "seat": b["seat"], "console": b["console"], "rate": b["rate"] or 0,
            "start_ts": b["start_ts"], "end_ts": b["end_ts"], "minutes": b["minutes"], "booked": b["booked"],
            "prev_cost": b["prev_cost"] or 0, "history": b["history"] or "", "admin": b["admin"],
            "running": is_running(b), "tcost": tcost, "items_sum": items_sum, "total": total, "paid": paid,
            "debt": debt, "game_debt": game, "goods_debt": goods, "items": items}


def product_list():
    result = [{"id": p["id"], "name": p["name"], "price": p["price"]}
              for p in q("SELECT * FROM products ORDER BY name")]
    seen = {p["name"].casefold() for p in result}
    for r in q("SELECT name, price FROM items ORDER BY id DESC LIMIT 2000"):
        if r["name"].casefold() not in seen:
            seen.add(r["name"].casefold())
            result.append({"id": None, "name": r["name"], "price": r["price"]})
    return result


def app_state(uid, name):
    bills = q("""SELECT b.*,
        (SELECT COALESCE(SUM(price*qty),0) FROM items WHERE bill_id=b.id) AS s_items,
        (SELECT COALESCE(SUM(amount),0) FROM payments WHERE bill_id=b.id) AS s_paid
        FROM bills b WHERE deleted=0 ORDER BY id""")
    opened = [bill_view(b) for b in bills
              if is_running(b) or time_cost(b)[1] + b["s_items"] - b["s_paid"] != 0]
    admins = [{"id": a["id"], "name": a["name"]} for a in q("SELECT * FROM admins")] if is_owner(uid) else []
    return {"now": now(), "me": {"name": name, "owner": is_owner(uid)}, "prices": NARX,
            "bills": opened, "products": product_list(), "admins": admins}


def collect(period):
    a, z = day_range(int(period))
    bills = q("SELECT * FROM bills WHERE deleted=0 AND created>=? AND created<? ORDER BY id DESC", (a, z))
    pays = q("""SELECT p.* FROM payments p JOIN bills b ON b.id=p.bill_id
                WHERE b.deleted=0 AND p.ts>=? AND p.ts<?""", (a, z))
    result = {"game": 0, "goods": 0, "debt": 0, "bills": []}
    sold, admins = {}, {}
    for b in bills:
        mins, tcost, items_sum, total, paid, debt = totals(b)
        result["game"] += tcost
        result["goods"] += items_sum
        result["debt"] += max(debt, 0)
        for r in q("SELECT * FROM items WHERE bill_id=?", (b["id"],)):
            row = sold.setdefault(r["name"], [r["name"], 0, 0])
            row[1] += r["qty"]
            row[2] += r["qty"] * r["price"]
        status = ("o'ynayapti" if is_running(b) else "qarz " + money(debt) if debt > 0
                  else "qaytim " + money(-debt) if debt < 0 else "to'langan")
        result["bills"].append({"id": b["id"], "seat": b["seat"], "console": b["console"], "total": total,
                                "status": status, "admin": b["admin"],
                                "when": datetime.fromtimestamp(b["created"], TZ).strftime("%d.%m %H:%M")})
    for p in pays:
        admins[p["admin"]] = admins.get(p["admin"], 0) + p["amount"]
    result["received"] = sum(p["amount"] for p in pays)
    result["sold"] = sorted(sold.values(), key=lambda x: -x[2])
    result["admins"] = list(admins.items())
    return result


def text_of(args, key, limit=40):
    value = str(args.get(key) or "").strip()[:limit]
    if not value:
        raise Fail("Maydon bo'sh qolmasin.")
    return value


def number(value, low, high):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise Fail("Son noto'g'ri.")
    return value


def add_payment(bid, amount, name, kind):
    run("INSERT INTO payments(bill_id,amount,admin,ts,kind) VALUES(?,?,?,?,?)", (bid, amount, name, now(), kind))


def new_bill(seat, name, uid, console=None, start=None, minutes=None):
    return run("""INSERT INTO bills(seat,console,rate,start_ts,minutes,admin,admin_id,created)
                  VALUES(?,?,?,?,?,?,?,?)""",
               (seat, console, NARX.get(console), start, minutes, name, uid, now()))


def parse_start(value):
    if not value:
        return now()
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", str(value))
    if not match or int(match[1]) > 23 or int(match[2]) > 59:
        raise Fail("Kirgan vaqti noto'g'ri.")
    current = datetime.now(TZ)
    start = current.replace(hour=int(match[1]), minute=int(match[2]), second=0, microsecond=0)
    if start > current:
        start -= timedelta(days=1)
    if current - start > timedelta(hours=12):
        raise Fail("Kirgan vaqti noto'g'ri (kelajak yoki 12 soatdan eski).")
    return int(start.timestamp())


def move(b, console, seat):
    if console not in NARX or not is_running(b):
        raise Fail("Bu vaqt allaqachon tugatilgan.")
    busy = find_running(console, seat)
    if busy and busy["id"] != b["id"]:
        raise Fail(f"{console} da «{seat}» band.")
    if console == b["console"] and seat == b["seat"]:
        raise Fail("Joy o'zgarmadi.")
    moment = now()
    used = max(0, (moment - b["start_ts"]) // 60)
    rest = None
    if b["minutes"] is not None:
        if used < b["minutes"]:
            rest = b["minutes"] - used
        else:
            used = b["minutes"]
    part = time_cost(dict(b, minutes=used, prev_cost=0))[1]
    line = (f"{b['console']} «{b['seat']}»: {hm(b['start_ts'])}–{hm(b['start_ts'] + used * 60)} "
            f"({dur(used)}) = {money(part)}\n")
    run("""UPDATE bills SET console=?, rate=?, seat=?, start_ts=?, minutes=?, notified=0,
           prev_cost=COALESCE(prev_cost,0)+?, history=COALESCE(history,'')||? WHERE id=?""",
        (console, NARX[console], seat, moment, rest, part, line, b["id"]))


def notify_owner(text):
    def send():
        try:
            bot.send_message(OWNER_ID, text)
        except Exception as e:
            print("Owner xabari:", e)
    threading.Thread(target=send, daemon=True).start()


OWNER_ACTIONS = {"delete_bill", "product_add", "product_del", "admin_add", "admin_del", "pdf", "backup"}


def change(action, args, uid, name):
    """Bitta amalni bajaradi: (hisob raqami, xabar, hisobot)."""
    bid, msg, report = None, "", None
    if action == "state":
        pass
    elif action == "open":
        console, seat = args.get("console"), text_of(args, "seat")
        if console not in NARX:
            raise Fail("PS ni tanlang.")
        minutes = args.get("minutes")
        if minutes is not None:
            number(minutes, 1, 1440)
        if find_running(console, seat):
            raise Fail("Bu joyda vaqt allaqachon ochiq.")
        bid = new_bill(seat, name, uid, console, parse_start(args.get("start")), minutes)
        msg = "Vaqt ochildi"
    elif action == "tab":
        bid = new_bill(text_of(args, "seat"), name, uid)
    elif action == "report":
        if args.get("period") not in ("0", "1", "7"):
            raise Fail("Davr noto'g'ri.")
        report = collect(args["period"])
    elif action == "product_add":
        run("INSERT INTO products(name,price) VALUES(?,?)",
            (text_of(args, "name"), number(args.get("price"), 1, 10_000_000)))
        msg = "Saqlandi"
    elif action == "product_del":
        run("DELETE FROM products WHERE id=?", (number(args.get("id"), 1, 10**12),))
    elif action == "admin_add":
        ident = str(args.get("id") or "")
        if not re.fullmatch(r"\d{5,15}", ident):
            raise Fail("ID faqat raqamlardan iborat bo'ladi.")
        run("INSERT OR REPLACE INTO admins(id,name) VALUES(?,?)",
            (int(ident), str(args.get("name") or "").strip()[:30] or ident))
        msg = "Admin qo'shildi"
    elif action == "admin_del":
        run("DELETE FROM admins WHERE id=?", (number(args.get("id"), 1, 10**15),))
        msg = "Admin chiqarildi"
    elif action in ("qty", "pay_item"):
        item = q1("SELECT * FROM items WHERE id=?", (number(args.get("item"), 1, 10**12),))
        b = get_bill(item["bill_id"]) if item else None
        if not b:
            raise Fail("Bu mahsulot o'chirilgan.")
        bid = b["id"]
        if action == "pay_item":
            done = min(item["paid_qty"] or 0, item["qty"])
            count = number(args.get("count"), 1, 100)
            amount = min(item["price"] * count, debts(b)[1])
            if done != args.get("seen") or count > item["qty"] - done or amount <= 0:
                raise Fail("Summa o'zgargan, qaytadan qarang.")
            run("UPDATE items SET paid_qty=? WHERE id=?", (done + count, item["id"]))
            add_payment(bid, amount, name, "mahsulot")
            msg = f"{money(amount)} qabul qilindi"
        elif args.get("op") == "p":
            run("UPDATE items SET qty=qty+1 WHERE id=?", (item["id"],))
        elif args.get("op") == "m":
            if item["qty"] <= 1:
                run("DELETE FROM items WHERE id=?", (item["id"],))
            else:
                run("UPDATE items SET qty=qty-1, paid_qty=MIN(COALESCE(paid_qty,0), qty-1) WHERE id=?",
                    (item["id"],))
            if not is_owner(uid):
                notify_owner(f"ℹ️ {escape(name)} №{bid} {escape(b['seat'])} hisobidan "
                             f"1 ta {escape(item['name'])} o'chirdi.")
    else:
        b = get_bill(number(args.get("id"), 1, 10**12))
        if not b:
            raise Fail("Hisob topilmadi.")
        bid = b["id"]
        vip = is_running(b) and b["minutes"] is None
        if action == "bill":
            pass
        elif action == "stop":
            if not is_running(b):
                raise Fail("Vaqt allaqachon tugatilgan.")
            if args.get("mode") == "early" and b["minutes"] is not None:
                elapsed = max(0, (now() - b["start_ts"]) // 60)
                used = number(args.get("used"), 0, min(elapsed, b["minutes"]))
                run("UPDATE bills SET booked=minutes, minutes=?, end_ts=? WHERE id=?",
                    (used, b["start_ts"] + used * 60, bid))
            else:
                run("UPDATE bills SET end_ts=? WHERE id=?", (now(), bid))
            msg = "Vaqt tugatildi"
        elif action == "extend":
            if not is_running(b) or b["minutes"] is None:
                raise Fail("Uzaytirib bo'lmaydi.")
            run("UPDATE bills SET minutes=minutes+?, notified=0 WHERE id=?", (number(args.get("add"), 1, 600), bid))
            msg = "Vaqt uzaytirildi"
        elif action == "move":
            move(b, args.get("console"), text_of(args, "seat"))
            msg = "Ko'chirildi"
        elif action == "pay":
            game, goods = debts(b)
            game = 0 if vip else game
            parts = {"m": [("mahsulot", goods)], "v": [("vaqt", game)],
                     "h": [("vaqt", game), ("mahsulot", goods)]}.get(args.get("kind"), [])
            amount = sum(x for _, x in parts)
            if amount <= 0 or amount != args.get("amount"):
                raise Fail("Summa o'zgargan, qaytadan qarang.")
            for kind, value in parts:
                if value > 0:
                    add_payment(bid, value, name, kind)
            if args["kind"] in ("m", "h"):
                run("UPDATE items SET paid_qty=qty WHERE bill_id=?", (bid,))
            msg = f"{money(amount)} qabul qilindi"
        elif action == "refund":
            mins, tcost, items_sum, total, paid, debt = totals(b)
            back = -debt
            if vip or back <= 0 or back != args.get("amount"):
                raise Fail("Qaytim summasi o'zgargan.")
            game_paid = q1("SELECT COALESCE(SUM(amount),0) s FROM payments WHERE bill_id=? AND kind='vaqt'", (bid,))["s"]
            from_time = min(back, max(game_paid - tcost, 0))
            for kind, value in (("vaqt", from_time), ("mahsulot", back - from_time)):
                if value > 0:
                    add_payment(bid, -value, name, kind)
            msg = f"{money(back)} qaytim yozildi"
        elif action == "add_item":
            title, price = text_of(args, "name"), number(args.get("price"), 1, 10_000_000)
            qty = number(args.get("qty"), 1, 100)
            if not debts(b)[1]:
                run("UPDATE items SET paid_qty=qty WHERE bill_id=?", (bid,))
            same = q1("SELECT id FROM items WHERE bill_id=? AND name=? AND price=?", (bid, title, price))
            if same:
                run("UPDATE items SET qty=qty+? WHERE id=?", (qty, same["id"]))
            else:
                run("INSERT INTO items(bill_id,name,price,qty,admin,ts) VALUES(?,?,?,?,?,?)",
                    (bid, title, price, qty, name, now()))
            if not any(p["name"].casefold() == title.casefold() for p in q("SELECT name FROM products")):
                run("INSERT INTO products(name,price) VALUES(?,?)", (title, price))
            msg = f"{title} qo'shildi"
        elif action == "delete_bill":
            run("UPDATE bills SET deleted=1 WHERE id=?", (bid,))
            msg = "O'chirildi"
        else:
            raise Fail("Noma'lum amal.")
    return bid, msg, report


def handle_api(body):
    uid = name = None
    try:
        user = check_init(body.get("init"))
        uid = int(user["id"])
        if not is_admin(uid):
            raise Fail(f"Sizga ruxsat yo'q. ID: {uid}")
        row = q1("SELECT name FROM admins WHERE id=?", (uid,))
        name = row["name"] if row else user.get("first_name") or str(uid)
        action, args = str(body.get("action")), body.get("args") or {}
        if action in OWNER_ACTIONS and not is_owner(uid):
            raise Fail("Bu amal faqat egasi uchun.")
        if action in ("pdf", "backup"):          # sekin ishlar qulfsiz bajariladi
            if action == "pdf":
                send_report(uid, str(args.get("period")))
            else:
                send_backup(uid)
            bid, msg, report = None, "Fayl botga yuborildi", None
        else:
            with lock:
                bid, msg, report = change(action, args, uid, name)
        with lock:
            found = get_bill(bid) if bid else None
            return {"ok": True, "msg": msg, "report": report, "bill": bill_view(found) if found else None,
                    "state": app_state(uid, name)}
    except Fail as e:
        answer = {"ok": False, "error": str(e)}
        if name:
            with lock:
                answer["state"] = app_state(uid, name)
        return answer
    except Exception:
        traceback.print_exc()
        return {"ok": False, "error": "Serverda xatolik. Qayta urinib ko'ring."}


class Web(BaseHTTPRequestHandler):
    def reply(self, data, kind="text/plain", code=200, body=True):
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if body:
            self.wfile.write(data)

    def page(self, body):
        if self.path.split("?")[0] != "/app":
            return self.reply(b"OK", body=body)
        with open(APP_FILE, encoding="utf-8") as f:
            html = f.read()
        inject = ('<script src="https://telegram.org/js/telegram-web-app.js"></script>'
                  "<script>window.PRIMEX_LIVE=true</script>")
        self.reply(html.replace("<!--TG-->", inject, 1).encode(), "text/html", body=body)

    def do_GET(self):
        self.page(True)

    def do_HEAD(self):
        self.page(False)

    def do_POST(self):
        try:
            size = int(self.headers.get("Content-Length", 0))
            if self.path != "/api" or not 0 < size <= 20000:
                return self.reply(b"", code=404)
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self.reply(b"", code=400)
        self.reply(json.dumps(handle_api(body), ensure_ascii=False).encode(), "application/json")

    def log_message(self, *args):
        pass


def web_server():
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", 10000))), Web).serve_forever()


CYR = dict(zip("абвгдежзийклмнопрстуфхцчшщъыьэюяёўқғҳ",
               ["a","b","v","g","d","e","j","z","i","y","k","l","m","n","o","p","r","s","t","u","f","x","ts",
                "ch","sh","sh","'","i","","e","yu","ya","yo","o'","q","g'","h"]))


PERIODS = {"0": "Bugun", "1": "Kecha", "7": "Oxirgi 7 kun", "all": "Hammasi"}


def pdf_fonts():
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    folder = "/usr/share/fonts/truetype/dejavu/"
    try:
        pdfmetrics.registerFont(TTFont("DJ", folder + "DejaVuSans.ttf"))
        pdfmetrics.registerFont(TTFont("DJB", folder + "DejaVuSans-Bold.ttf"))
        return "DJ", "DJB", True
    except Exception:
        return "Helvetica", "Helvetica-Bold", False


def make_report(period):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    font, bold, unicode_ok = pdf_fonts()

    def clean(text):
        text = str(text).replace("\u02bb", "'").replace("\u2019", "'").replace("\u2018", "'")
        if not unicode_ok:
            text = "".join(CYR.get(c, CYR.get(c.lower(), c).capitalize() if c.lower() in CYR else c)
                           for c in text)
            text = text.encode("cp1252", "replace").decode("cp1252")
        return text

    def style(name, size, color="#1f1b2e", face=None, align=0):
        return ParagraphStyle(name, fontName=face or font, fontSize=size, leading=size * 1.35,
                              textColor=colors.HexColor(color), alignment=align)

    cell, right = style("c", 8), style("r", 8, align=2)
    head = style("h", 8, "#ffffff", bold)
    title = style("t", 20, "#3b1d78", bold)
    section = style("s", 12, "#3b1d78", bold)

    def P(text, st=cell):
        return Paragraph(escape(clean(text), quote=False).replace("\n", "<br/>"), st)

    def num(n):
        return f"{int(n):,}".replace(",", " ")

    def table(header, rows, widths, money_cols=(), total=None):
        data = [[P(h, head) for h in header]]
        for row in rows + ([total] if total else []):
            data.append([P(v, right if i in money_cols else cell) for i, v in enumerate(row)])
        t = Table(data, colWidths=[w * mm for w in widths], repeatRows=1)
        look = [("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#3b1d78")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f3f0fa")]),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cfc7e6")),
                ("VALIGN", (0, 0), (-1, -1), "TOP")]
        if total:
            look.append(("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#ffe9a8")))
        t.setStyle(TableStyle(look))
        return t

    if period == "all":
        a, z = 0, 2 ** 40
    else:
        a, z = day_range(int(period))
    with lock:
        bills = q("SELECT * FROM bills WHERE deleted=0 AND created>=? AND created<? ORDER BY id", (a, z))
        pays = q("""SELECT p.* FROM payments p JOIN bills b ON b.id=p.bill_id
                    WHERE b.deleted=0 AND p.ts>=? AND p.ts<?""", (a, z))
        rows, debtors, goods, game_sum, goods_sum, total_sum = [], [], {}, 0, 0, 0
        for b in bills:
            mins, tcost, items_sum, total, paid, debt = totals(b)
            game_sum += tcost
            goods_sum += items_sum
            total_sum += total
            play = "-"
            if b["console"]:
                end = b["end_ts"]
                if b["minutes"] is not None:
                    end = b["start_ts"] + b["minutes"] * 60
                play = (b["history"] or "") + (f"{b['console']}: {hm(b['start_ts'])}–"
                                               f"{hm(end) if end else '...'}")
            names = []
            for r in q("SELECT * FROM items WHERE bill_id=? ORDER BY id", (b["id"],)):
                names.append(f"{r['name']} × {r['qty']}")
                count, value = goods.get(r["name"], (0, 0))
                goods[r["name"]] = (count + r["qty"], value + r["qty"] * r["price"])
            if is_running(b):
                status = "O'ynayapti"
            elif debt > 0:
                status = f"Qarz {num(debt)}"
            elif debt < 0:
                status = f"Qaytim {num(-debt)}"
            else:
                status = "To'langan"
            if debt > 0:
                debtors.append([str(b["id"]), b["seat"], num(debt)])
            when = datetime.fromtimestamp(b["created"], TZ).strftime("%d.%m %H:%M")
            rows.append([str(b["id"]), f"{b['seat']}\n{when}", play, "\n".join(names) or "-",
                         num(tcost), num(items_sum), num(total), f"{status}\n({b['admin']})"])
    received = sum(x["amount"] for x in pays)
    by_admin = {}
    for x in pays:
        by_admin[x["admin"]] = by_admin.get(x["admin"], 0) + x["amount"]

    now_text = datetime.now(TZ).strftime("%d.%m.%Y %H:%M")
    story = [P("PRIME X — HISOBOT", title),
             P(f"{PERIODS[period]}  •  tuzilgan vaqt: {now_text}  •  summalar so'mda"), Spacer(1, 4 * mm)]
    cards = Table([[P(t, style("k", 8, "#5b5478", align=1)) for t in
                    ("O'yin", "Mahsulot", "Qo'lga tushgan pul", "Qarz")],
                   [P(num(v), style("v", 14, c, bold, 1)) for v, c in
                    ((game_sum, "#3b1d78"), (goods_sum, "#3b1d78"), (received, "#12703a"),
                     (sum(int(d[2].replace(" ", "")) for d in debtors), "#b3261e"))]],
                  colWidths=[47.5 * mm] * 4)
    cards.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f3f0fa")),
                               ("INNERGRID", (0, 0), (-1, -1), 3, colors.white),
                               ("BOTTOMPADDING", (0, 1), (-1, 1), 9)]))
    story += [cards, Spacer(1, 5 * mm), P(f"Hisoblar ({len(rows)} ta)", section), Spacer(1, 2 * mm)]
    if rows:
        story.append(table(["№", "Joy / sana", "O'yin vaqti", "Mahsulotlar", "O'yin", "Mahsulot",
                            "Jami", "Holat / admin"], rows, [8, 22, 34, 36, 18, 22, 19, 31], (4, 5, 6),
                           ["", "JAMI", "", "", num(game_sum), num(goods_sum), num(total_sum), ""]))
    else:
        story.append(P("Bu davrda hisob yo'q."))
    if goods:
        sold = sorted(goods.items(), key=lambda x: -x[1][1])
        story += [Spacer(1, 6 * mm), P("Sotilgan mahsulotlar", section), Spacer(1, 2 * mm),
                  table(["Mahsulot", "Soni", "Summa"], [[n, str(c), num(v)] for n, (c, v) in sold],
                        [110, 30, 50], (1, 2),
                        ["JAMI", str(sum(c for c, _ in goods.values())), num(goods_sum)])]
    if by_admin:
        story += [Spacer(1, 6 * mm), P("Adminlar qabul qilgan pul", section), Spacer(1, 2 * mm),
                  table(["Admin", "Summa"], [[n, num(v)] for n, v in by_admin.items()],
                        [140, 50], (1,), ["JAMI", num(received)])]
    if debtors:
        story += [Spacer(1, 6 * mm), P("Qarzdorlar", section), Spacer(1, 2 * mm),
                  table(["№", "Ism / joy", "Qarz"], debtors, [20, 120, 50], (2,))]

    out = io.BytesIO()
    SimpleDocTemplate(out, pagesize=A4, leftMargin=10 * mm, rightMargin=10 * mm,
                      topMargin=10 * mm, bottomMargin=10 * mm, title="Prime X hisobot").build(story)
    return out.getvalue()


def send_report(cid, period):
    if period not in PERIODS:
        return
    data = io.BytesIO(make_report(period))
    name = f"PrimeX_hisobot_{datetime.now(TZ):%d.%m.%Y_%H-%M}.pdf"
    data.name = name
    bot.send_document(cid, data, visible_file_name=name, caption=f"📄 Hisobot: {PERIODS[period]}")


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
                init_meta()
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


def ensure_pin():
    """Boshqa xabar pin qilingan bo'lsa, baza xabarini qayta pin qiladi."""
    with save_lock:
        if not backup["msg_id"]:
            return
        pinned = bot.get_chat(OWNER_ID).pinned_message
        if pinned and pinned.message_id == backup["msg_id"]:
            return
        try:
            bot.pin_chat_message(OWNER_ID, backup["msg_id"], disable_notification=True)
        except Exception as e:
            if "not found" not in str(e):
                raise
            backup.update(msg_id=None, force=True)


def backup_loop():
    step = 0
    while True:
        time.sleep(10)
        step += 1
        try:
            save_to_telegram()
            if step % 30 == 0:
                ensure_pin()
        except Exception as e:
            print("Saqlashda xato:", e)


def daily_report():
    """Har kuni 00:00 da (yoki server yonishi bilan) kechagi kun hisoboti."""
    today = datetime.now(TZ).date()
    row = q1("SELECT value FROM meta WHERE key='report_day'")
    if row and row["value"] == str(today):
        return
    if row:
        day = today - timedelta(days=1)
        data = io.BytesIO(make_report("1"))
        data.name = f"PrimeX_{day:%d.%m.%Y}.pdf"
        bot.send_document(OWNER_ID, data, visible_file_name=data.name,
                          caption=f"📊 Kunlik hisobot: {day:%d.%m.%Y}")
    run("INSERT OR REPLACE INTO meta(key,value) VALUES('report_day',?)", (str(today),))
    if row:
        try:
            send_backup(OWNER_ID)
        except Exception as e:
            print("Kunlik nusxa:", e)


def daily_loop():
    while True:
        try:
            daily_report()
        except Exception as e:
            print("Kunlik hisobotda xato:", e)
        time.sleep(30)


def shutdown(*args):
    try:
        save_to_telegram()
    finally:
        os._exit(0)


def send_backup(chat_id):
    with tempfile.TemporaryDirectory() as folder:
        path, _ = snapshot(folder)
        with open(path, "rb") as f:
            bot.send_document(chat_id, f, visible_file_name=f"primex_{datetime.now(TZ):%Y%m%d_%H%M}.db")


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
    backup["force"] = True
    bot.send_message(m.chat.id, "✅ Baza tiklandi.")


def app_button(path=""):
    kb = types.InlineKeyboardMarkup()
    if APP_URL:
        kb.add(types.InlineKeyboardButton("📱 Prime X ni ochish", web_app=types.WebAppInfo(APP_URL + "/app")))
    return kb


def private_admin(m):
    if m.chat.type != "private":
        return False
    if not is_admin(m.from_user.id):
        bot.send_message(m.chat.id, f"⛔ Sizga ruxsat yo'q.\nSizning ID: <code>{m.from_user.id}</code>")
        return False
    return True


@bot.message_handler(commands=["id"])
@safe
def cmd_id(m):
    bot.send_message(m.chat.id, f"Sizning ID: <code>{m.from_user.id}</code>")


@bot.message_handler(content_types=["text"])
@safe
def cmd_start(m):
    if not private_admin(m):
        return
    bot.send_message(m.chat.id, "👑 <b>Prime X</b>", reply_markup=types.ReplyKeyboardRemove())
    if APP_URL:
        bot.send_message(m.chat.id, "Hamma ish endi ilovada 👇", reply_markup=app_button())
    else:
        bot.send_message(m.chat.id, "Ilova manzili topilmadi (RENDER_EXTERNAL_URL).")


def set_menu():
    if not APP_URL:
        return
    try:
        bot.set_chat_menu_button(menu_button=types.MenuButtonWebApp(
            type="web_app", text="Prime X", web_app=types.WebAppInfo(APP_URL + "/app")))
    except Exception as e:
        print("Menyu tugmasi:", e)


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
                                 reply_markup=app_button())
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
    set_menu()
    threading.Thread(target=backup_loop, daemon=True).start()
    threading.Thread(target=daily_loop, daemon=True).start()
    threading.Thread(target=reminder_loop, daemon=True).start()
    print("Prime X Admin ishga tushdi ✅")
    bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)
import hashlib
import hmac
import io
import json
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
from urllib.parse import parse_qsl

import telebot
from telebot import types

TOKEN = "9214320439:AAH2eeqwb3H62ne0fOGVY67BfRbquth2nYA"
OWNER_ID = 6563439963

NARX = {"PS3": 20000, "PS4": 30000, "PS5": 40000}
KUN_BOSHI = 0
YAXLITLASH = 100
TZ = timezone(timedelta(hours=5))
APP_URL = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
APP_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.html")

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


def init_meta():
    with lock:
        db.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
        db.commit()


init_meta()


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


def find_running(console, seat):
    for b in q("SELECT * FROM bills WHERE deleted=0 AND end_ts IS NULL AND console=?", (console,)):
        if b["seat"].casefold() == seat.casefold():
            return b
    return None


def get_bill(bid):
    return q1("SELECT * FROM bills WHERE id=? AND deleted=0", (bid,))


def day_range(offset):
    d = datetime.now(TZ) - timedelta(hours=KUN_BOSHI)
    start = d.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=KUN_BOSHI)
    if offset == 7:
        return int((start - timedelta(days=6)).timestamp()), int((start + timedelta(days=1)).timestamp())
    start -= timedelta(days=offset)
    return int(start.timestamp()), int((start + timedelta(days=1)).timestamp())


class Fail(Exception):
    pass


def check_init(init):
    """Telegram yuborgan ma'lumot haqiqiyligini tekshiradi."""
    data = dict(parse_qsl(init or "", keep_blank_values=True))
    given = data.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    good = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not given or not hmac.compare_digest(good, given):
        raise Fail("Ilovani bot orqali qayta oching.")
    if time.time() - int(data.get("auth_date", 0)) > 86400:
        raise Fail("Sessiya eskirdi. Ilovani yopib, qayta oching.")
    return json.loads(data["user"])


def bill_view(b):
    mins, tcost, items_sum, total, paid, debt = totals(b)
    game, goods = debts(b)
    items = [{"id": r["id"], "name": r["name"], "price": r["price"], "qty": r["qty"], "paid_qty": r["paid_qty"] or 0}
             for r in q("SELECT * FROM items WHERE bill_id=? ORDER BY id", (b["id"],))]
    return {"id": b["id"], "seat": b["seat"], "console": b["console"], "rate": b["rate"] or 0,
            "start_ts": b["start_ts"], "end_ts": b["end_ts"], "minutes": b["minutes"], "booked": b["booked"],
            "prev_cost": b["prev_cost"] or 0, "history": b["history"] or "", "admin": b["admin"],
            "running": is_running(b), "tcost": tcost, "items_sum": items_sum, "total": total, "paid": paid,
            "debt": debt, "game_debt": game, "goods_debt": goods, "items": items}


def product_list():
    result = [{"id": p["id"], "name": p["name"], "price": p["price"]}
              for p in q("SELECT * FROM products ORDER BY name")]
    seen = {p["name"].casefold() for p in result}
    for r in q("SELECT name, price FROM items ORDER BY id DESC LIMIT 2000"):
        if r["name"].casefold() not in seen:
            seen.add(r["name"].casefold())
            result.append({"id": None, "name": r["name"], "price": r["price"]})
    return result


def app_state(uid, name):
    bills = q("""SELECT b.*,
        (SELECT COALESCE(SUM(price*qty),0) FROM items WHERE bill_id=b.id) AS s_items,
        (SELECT COALESCE(SUM(amount),0) FROM payments WHERE bill_id=b.id) AS s_paid
        FROM bills b WHERE deleted=0 ORDER BY id""")
    opened = [bill_view(b) for b in bills
              if is_running(b) or time_cost(b)[1] + b["s_items"] - b["s_paid"] != 0]
    admins = [{"id": a["id"], "name": a["name"]} for a in q("SELECT * FROM admins")] if is_owner(uid) else []
    return {"now": now(), "me": {"name": name, "owner": is_owner(uid)}, "prices": NARX,
            "bills": opened, "products": product_list(), "admins": admins}


def collect(period):
    a, z = day_range(int(period))
    bills = q("SELECT * FROM bills WHERE deleted=0 AND created>=? AND created<? ORDER BY id DESC", (a, z))
    pays = q("""SELECT p.* FROM payments p JOIN bills b ON b.id=p.bill_id
                WHERE b.deleted=0 AND p.ts>=? AND p.ts<?""", (a, z))
    result = {"game": 0, "goods": 0, "debt": 0, "bills": []}
    sold, admins = {}, {}
    for b in bills:
        mins, tcost, items_sum, total, paid, debt = totals(b)
        result["game"] += tcost
        result["goods"] += items_sum
        result["debt"] += max(debt, 0)
        for r in q("SELECT * FROM items WHERE bill_id=?", (b["id"],)):
            row = sold.setdefault(r["name"], [r["name"], 0, 0])
            row[1] += r["qty"]
            row[2] += r["qty"] * r["price"]
        status = ("o'ynayapti" if is_running(b) else "qarz " + money(debt) if debt > 0
                  else "qaytim " + money(-debt) if debt < 0 else "to'langan")
        result["bills"].append({"id": b["id"], "seat": b["seat"], "console": b["console"], "total": total,
                                "status": status, "admin": b["admin"],
                                "when": datetime.fromtimestamp(b["created"], TZ).strftime("%d.%m %H:%M")})
    for p in pays:
        admins[p["admin"]] = admins.get(p["admin"], 0) + p["amount"]
    result["received"] = sum(p["amount"] for p in pays)
    result["sold"] = sorted(sold.values(), key=lambda x: -x[2])
    result["admins"] = list(admins.items())
    return result


def text_of(args, key, limit=40):
    value = str(args.get(key) or "").strip()[:limit]
    if not value:
        raise Fail("Maydon bo'sh qolmasin.")
    return value


def number(value, low, high):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise Fail("Son noto'g'ri.")
    return value


def add_payment(bid, amount, name, kind):
    run("INSERT INTO payments(bill_id,amount,admin,ts,kind) VALUES(?,?,?,?,?)", (bid, amount, name, now(), kind))


def new_bill(seat, name, uid, console=None, start=None, minutes=None):
    return run("""INSERT INTO bills(seat,console,rate,start_ts,minutes,admin,admin_id,created)
                  VALUES(?,?,?,?,?,?,?,?)""",
               (seat, console, NARX.get(console), start, minutes, name, uid, now()))


def parse_start(value):
    if not value:
        return now()
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", str(value))
    if not match or int(match[1]) > 23 or int(match[2]) > 59:
        raise Fail("Kirgan vaqti noto'g'ri.")
    current = datetime.now(TZ)
    start = current.replace(hour=int(match[1]), minute=int(match[2]), second=0, microsecond=0)
    if start > current:
        start -= timedelta(days=1)
    if current - start > timedelta(hours=12):
        raise Fail("Kirgan vaqti noto'g'ri (kelajak yoki 12 soatdan eski).")
    return int(start.timestamp())


def move(b, console, seat):
    if console not in NARX or not is_running(b):
        raise Fail("Bu vaqt allaqachon tugatilgan.")
    busy = find_running(console, seat)
    if busy and busy["id"] != b["id"]:
        raise Fail(f"{console} da «{seat}» band.")
    if console == b["console"] and seat == b["seat"]:
        raise Fail("Joy o'zgarmadi.")
    moment = now()
    used = max(0, (moment - b["start_ts"]) // 60)
    rest = None
    if b["minutes"] is not None:
        if used < b["minutes"]:
            rest = b["minutes"] - used
        else:
            used = b["minutes"]
    part = time_cost(dict(b, minutes=used, prev_cost=0))[1]
    line = (f"{b['console']} «{b['seat']}»: {hm(b['start_ts'])}–{hm(b['start_ts'] + used * 60)} "
            f"({dur(used)}) = {money(part)}\n")
    run("""UPDATE bills SET console=?, rate=?, seat=?, start_ts=?, minutes=?, notified=0,
           prev_cost=COALESCE(prev_cost,0)+?, history=COALESCE(history,'')||? WHERE id=?""",
        (console, NARX[console], seat, moment, rest, part, line, b["id"]))


def notify_owner(text):
    def send():
        try:
            bot.send_message(OWNER_ID, text)
        except Exception as e:
            print("Owner xabari:", e)
    threading.Thread(target=send, daemon=True).start()


OWNER_ACTIONS = {"delete_bill", "product_add", "product_del", "admin_add", "admin_del", "pdf", "backup"}


def change(action, args, uid, name):
    """Bitta amalni bajaradi: (hisob raqami, xabar, hisobot)."""
    bid, msg, report = None, "", None
    if action == "state":
        pass
    elif action == "open":
        console, seat = args.get("console"), text_of(args, "seat")
        if console not in NARX:
            raise Fail("PS ni tanlang.")
        minutes = args.get("minutes")
        if minutes is not None:
            number(minutes, 1, 1440)
        if find_running(console, seat):
            raise Fail("Bu joyda vaqt allaqachon ochiq.")
        bid = new_bill(seat, name, uid, console, parse_start(args.get("start")), minutes)
        msg = "Vaqt ochildi"
    elif action == "tab":
        bid = new_bill(text_of(args, "seat"), name, uid)
    elif action == "report":
        if args.get("period") not in ("0", "1", "7"):
            raise Fail("Davr noto'g'ri.")
        report = collect(args["period"])
    elif action == "product_add":
        run("INSERT INTO products(name,price) VALUES(?,?)",
            (text_of(args, "name"), number(args.get("price"), 1, 10_000_000)))
        msg = "Saqlandi"
    elif action == "product_del":
        run("DELETE FROM products WHERE id=?", (number(args.get("id"), 1, 10**12),))
    elif action == "admin_add":
        ident = str(args.get("id") or "")
        if not re.fullmatch(r"\d{5,15}", ident):
            raise Fail("ID faqat raqamlardan iborat bo'ladi.")
        run("INSERT OR REPLACE INTO admins(id,name) VALUES(?,?)",
            (int(ident), str(args.get("name") or "").strip()[:30] or ident))
        msg = "Admin qo'shildi"
    elif action == "admin_del":
        run("DELETE FROM admins WHERE id=?", (number(args.get("id"), 1, 10**15),))
        msg = "Admin chiqarildi"
    elif action in ("qty", "pay_item"):
        item = q1("SELECT * FROM items WHERE id=?", (number(args.get("item"), 1, 10**12),))
        b = get_bill(item["bill_id"]) if item else None
        if not b:
            raise Fail("Bu mahsulot o'chirilgan.")
        bid = b["id"]
        if action == "pay_item":
            done = min(item["paid_qty"] or 0, item["qty"])
            count = number(args.get("count"), 1, 100)
            amount = min(item["price"] * count, debts(b)[1])
            if done != args.get("seen") or count > item["qty"] - done or amount <= 0:
                raise Fail("Summa o'zgargan, qaytadan qarang.")
            run("UPDATE items SET paid_qty=? WHERE id=?", (done + count, item["id"]))
            add_payment(bid, amount, name, "mahsulot")
            msg = f"{money(amount)} qabul qilindi"
        elif args.get("op") == "p":
            run("UPDATE items SET qty=qty+1 WHERE id=?", (item["id"],))
        elif args.get("op") == "m":
            if item["qty"] <= 1:
                run("DELETE FROM items WHERE id=?", (item["id"],))
            else:
                run("UPDATE items SET qty=qty-1, paid_qty=MIN(COALESCE(paid_qty,0), qty-1) WHERE id=?",
                    (item["id"],))
            if not is_owner(uid):
                notify_owner(f"ℹ️ {escape(name)} №{bid} {escape(b['seat'])} hisobidan "
                             f"1 ta {escape(item['name'])} o'chirdi.")
    else:
        b = get_bill(number(args.get("id"), 1, 10**12))
        if not b:
            raise Fail("Hisob topilmadi.")
        bid = b["id"]
        vip = is_running(b) and b["minutes"] is None
        if action == "bill":
            pass
        elif action == "stop":
            if not is_running(b):
                raise Fail("Vaqt allaqachon tugatilgan.")
            if args.get("mode") == "early" and b["minutes"] is not None:
                elapsed = max(0, (now() - b["start_ts"]) // 60)
                used = number(args.get("used"), 0, min(elapsed, b["minutes"]))
                run("UPDATE bills SET booked=minutes, minutes=?, end_ts=? WHERE id=?",
                    (used, b["start_ts"] + used * 60, bid))
            else:
                run("UPDATE bills SET end_ts=? WHERE id=?", (now(), bid))
            msg = "Vaqt tugatildi"
        elif action == "extend":
            if not is_running(b) or b["minutes"] is None:
                raise Fail("Uzaytirib bo'lmaydi.")
            run("UPDATE bills SET minutes=minutes+?, notified=0 WHERE id=?", (number(args.get("add"), 1, 600), bid))
            msg = "Vaqt uzaytirildi"
        elif action == "move":
            move(b, args.get("console"), text_of(args, "seat"))
            msg = "Ko'chirildi"
        elif action == "pay":
            game, goods = debts(b)
            game = 0 if vip else game
            parts = {"m": [("mahsulot", goods)], "v": [("vaqt", game)],
                     "h": [("vaqt", game), ("mahsulot", goods)]}.get(args.get("kind"), [])
            amount = sum(x for _, x in parts)
            if amount <= 0 or amount != args.get("amount"):
                raise Fail("Summa o'zgargan, qaytadan qarang.")
            for kind, value in parts:
                if value > 0:
                    add_payment(bid, value, name, kind)
            if args["kind"] in ("m", "h"):
                run("UPDATE items SET paid_qty=qty WHERE bill_id=?", (bid,))
            msg = f"{money(amount)} qabul qilindi"
        elif action == "refund":
            mins, tcost, items_sum, total, paid, debt = totals(b)
            back = -debt
            if vip or back <= 0 or back != args.get("amount"):
                raise Fail("Qaytim summasi o'zgargan.")
            game_paid = q1("SELECT COALESCE(SUM(amount),0) s FROM payments WHERE bill_id=? AND kind='vaqt'", (bid,))["s"]
            from_time = min(back, max(game_paid - tcost, 0))
            for kind, value in (("vaqt", from_time), ("mahsulot", back - from_time)):
                if value > 0:
                    add_payment(bid, -value, name, kind)
            msg = f"{money(back)} qaytim yozildi"
        elif action == "add_item":
            title, price = text_of(args, "name"), number(args.get("price"), 1, 10_000_000)
            qty = number(args.get("qty"), 1, 100)
            if not debts(b)[1]:
                run("UPDATE items SET paid_qty=qty WHERE bill_id=?", (bid,))
            same = q1("SELECT id FROM items WHERE bill_id=? AND name=? AND price=?", (bid, title, price))
            if same:
                run("UPDATE items SET qty=qty+? WHERE id=?", (qty, same["id"]))
            else:
                run("INSERT INTO items(bill_id,name,price,qty,admin,ts) VALUES(?,?,?,?,?,?)",
                    (bid, title, price, qty, name, now()))
            if not any(p["name"].casefold() == title.casefold() for p in q("SELECT name FROM products")):
                run("INSERT INTO products(name,price) VALUES(?,?)", (title, price))
            msg = f"{title} qo'shildi"
        elif action == "delete_bill":
            run("UPDATE bills SET deleted=1 WHERE id=?", (bid,))
            msg = "O'chirildi"
        else:
            raise Fail("Noma'lum amal.")
    return bid, msg, report


def handle_api(body):
    uid = name = None
    try:
        user = check_init(body.get("init"))
        uid = int(user["id"])
        if not is_admin(uid):
            raise Fail(f"Sizga ruxsat yo'q. ID: {uid}")
        row = q1("SELECT name FROM admins WHERE id=?", (uid,))
        name = row["name"] if row else user.get("first_name") or str(uid)
        action, args = str(body.get("action")), body.get("args") or {}
        if action in OWNER_ACTIONS and not is_owner(uid):
            raise Fail("Bu amal faqat egasi uchun.")
        if action in ("pdf", "backup"):          # sekin ishlar qulfsiz bajariladi
            if action == "pdf":
                send_report(uid, str(args.get("period")))
            else:
                send_backup(uid)
            bid, msg, report = None, "Fayl botga yuborildi", None
        else:
            with lock:
                bid, msg, report = change(action, args, uid, name)
        with lock:
            found = get_bill(bid) if bid else None
            return {"ok": True, "msg": msg, "report": report, "bill": bill_view(found) if found else None,
                    "state": app_state(uid, name)}
    except Fail as e:
        answer = {"ok": False, "error": str(e)}
        if name:
            with lock:
                answer["state"] = app_state(uid, name)
        return answer
    except Exception:
        traceback.print_exc()
        return {"ok": False, "error": "Serverda xatolik. Qayta urinib ko'ring."}


class Web(BaseHTTPRequestHandler):
    def reply(self, data, kind="text/plain", code=200, body=True):
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if body:
            self.wfile.write(data)

    def page(self, body):
        if self.path.split("?")[0] != "/app":
            return self.reply(b"OK", body=body)
        with open(APP_FILE, encoding="utf-8") as f:
            html = f.read()
        inject = ('<script src="https://telegram.org/js/telegram-web-app.js"></script>'
                  "<script>window.PRIMEX_LIVE=true</script>")
        self.reply(html.replace("<!--TG-->", inject, 1).encode(), "text/html", body=body)

    def do_GET(self):
        self.page(True)

    def do_HEAD(self):
        self.page(False)

    def do_POST(self):
        try:
            size = int(self.headers.get("Content-Length", 0))
            if self.path != "/api" or not 0 < size <= 20000:
                return self.reply(b"", code=404)
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self.reply(b"", code=400)
        self.reply(json.dumps(handle_api(body), ensure_ascii=False).encode(), "application/json")

    def log_message(self, *args):
        pass


def web_server():
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", 10000))), Web).serve_forever()


CYR = dict(zip("абвгдежзийклмнопрстуфхцчшщъыьэюяёўқғҳ",
               ["a","b","v","g","d","e","j","z","i","y","k","l","m","n","o","p","r","s","t","u","f","x","ts",
                "ch","sh","sh","'","i","","e","yu","ya","yo","o'","q","g'","h"]))


PERIODS = {"0": "Bugun", "1": "Kecha", "7": "Oxirgi 7 kun", "all": "Hammasi"}


def pdf_fonts():
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    folder = "/usr/share/fonts/truetype/dejavu/"
    try:
        pdfmetrics.registerFont(TTFont("DJ", folder + "DejaVuSans.ttf"))
        pdfmetrics.registerFont(TTFont("DJB", folder + "DejaVuSans-Bold.ttf"))
        return "DJ", "DJB", True
    except Exception:
        return "Helvetica", "Helvetica-Bold", False


def make_report(period):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    font, bold, unicode_ok = pdf_fonts()

    def clean(text):
        text = str(text).replace("\u02bb", "'").replace("\u2019", "'").replace("\u2018", "'")
        if not unicode_ok:
            text = "".join(CYR.get(c, CYR.get(c.lower(), c).capitalize() if c.lower() in CYR else c)
                           for c in text)
            text = text.encode("cp1252", "replace").decode("cp1252")
        return text

    def style(name, size, color="#1f1b2e", face=None, align=0):
        return ParagraphStyle(name, fontName=face or font, fontSize=size, leading=size * 1.35,
                              textColor=colors.HexColor(color), alignment=align)

    cell, right = style("c", 8), style("r", 8, align=2)
    head = style("h", 8, "#ffffff", bold)
    title = style("t", 20, "#3b1d78", bold)
    section = style("s", 12, "#3b1d78", bold)

    def P(text, st=cell):
        return Paragraph(escape(clean(text), quote=False).replace("\n", "<br/>"), st)

    def num(n):
        return f"{int(n):,}".replace(",", " ")

    def table(header, rows, widths, money_cols=(), total=None):
        data = [[P(h, head) for h in header]]
        for row in rows + ([total] if total else []):
            data.append([P(v, right if i in money_cols else cell) for i, v in enumerate(row)])
        t = Table(data, colWidths=[w * mm for w in widths], repeatRows=1)
        look = [("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#3b1d78")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f3f0fa")]),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cfc7e6")),
                ("VALIGN", (0, 0), (-1, -1), "TOP")]
        if total:
            look.append(("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#ffe9a8")))
        t.setStyle(TableStyle(look))
        return t

    if period == "all":
        a, z = 0, 2 ** 40
    else:
        a, z = day_range(int(period))
    with lock:
        bills = q("SELECT * FROM bills WHERE deleted=0 AND created>=? AND created<? ORDER BY id", (a, z))
        pays = q("""SELECT p.* FROM payments p JOIN bills b ON b.id=p.bill_id
                    WHERE b.deleted=0 AND p.ts>=? AND p.ts<?""", (a, z))
        rows, debtors, goods, game_sum, goods_sum, total_sum = [], [], {}, 0, 0, 0
        for b in bills:
            mins, tcost, items_sum, total, paid, debt = totals(b)
            game_sum += tcost
            goods_sum += items_sum
            total_sum += total
            play = "-"
            if b["console"]:
                end = b["end_ts"]
                if b["minutes"] is not None:
                    end = b["start_ts"] + b["minutes"] * 60
                play = (b["history"] or "") + (f"{b['console']}: {hm(b['start_ts'])}–"
                                               f"{hm(end) if end else '...'}")
            names = []
            for r in q("SELECT * FROM items WHERE bill_id=? ORDER BY id", (b["id"],)):
                names.append(f"{r['name']} × {r['qty']}")
                count, value = goods.get(r["name"], (0, 0))
                goods[r["name"]] = (count + r["qty"], value + r["qty"] * r["price"])
            if is_running(b):
                status = "O'ynayapti"
            elif debt > 0:
                status = f"Qarz {num(debt)}"
            elif debt < 0:
                status = f"Qaytim {num(-debt)}"
            else:
                status = "To'langan"
            if debt > 0:
                debtors.append([str(b["id"]), b["seat"], num(debt)])
            when = datetime.fromtimestamp(b["created"], TZ).strftime("%d.%m %H:%M")
            rows.append([str(b["id"]), f"{b['seat']}\n{when}", play, "\n".join(names) or "-",
                         num(tcost), num(items_sum), num(total), f"{status}\n({b['admin']})"])
    received = sum(x["amount"] for x in pays)
    by_admin = {}
    for x in pays:
        by_admin[x["admin"]] = by_admin.get(x["admin"], 0) + x["amount"]

    now_text = datetime.now(TZ).strftime("%d.%m.%Y %H:%M")
    story = [P("PRIME X — HISOBOT", title),
             P(f"{PERIODS[period]}  •  tuzilgan vaqt: {now_text}  •  summalar so'mda"), Spacer(1, 4 * mm)]
    cards = Table([[P(t, style("k", 8, "#5b5478", align=1)) for t in
                    ("O'yin", "Mahsulot", "Qo'lga tushgan pul", "Qarz")],
                   [P(num(v), style("v", 14, c, bold, 1)) for v, c in
                    ((game_sum, "#3b1d78"), (goods_sum, "#3b1d78"), (received, "#12703a"),
                     (sum(int(d[2].replace(" ", "")) for d in debtors), "#b3261e"))]],
                  colWidths=[47.5 * mm] * 4)
    cards.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f3f0fa")),
                               ("INNERGRID", (0, 0), (-1, -1), 3, colors.white),
                               ("BOTTOMPADDING", (0, 1), (-1, 1), 9)]))
    story += [cards, Spacer(1, 5 * mm), P(f"Hisoblar ({len(rows)} ta)", section), Spacer(1, 2 * mm)]
    if rows:
        story.append(table(["№", "Joy / sana", "O'yin vaqti", "Mahsulotlar", "O'yin", "Mahsulot",
                            "Jami", "Holat / admin"], rows, [8, 22, 34, 36, 18, 22, 19, 31], (4, 5, 6),
                           ["", "JAMI", "", "", num(game_sum), num(goods_sum), num(total_sum), ""]))
    else:
        story.append(P("Bu davrda hisob yo'q."))
    if goods:
        sold = sorted(goods.items(), key=lambda x: -x[1][1])
        story += [Spacer(1, 6 * mm), P("Sotilgan mahsulotlar", section), Spacer(1, 2 * mm),
                  table(["Mahsulot", "Soni", "Summa"], [[n, str(c), num(v)] for n, (c, v) in sold],
                        [110, 30, 50], (1, 2),
                        ["JAMI", str(sum(c for c, _ in goods.values())), num(goods_sum)])]
    if by_admin:
        story += [Spacer(1, 6 * mm), P("Adminlar qabul qilgan pul", section), Spacer(1, 2 * mm),
                  table(["Admin", "Summa"], [[n, num(v)] for n, v in by_admin.items()],
                        [140, 50], (1,), ["JAMI", num(received)])]
    if debtors:
        story += [Spacer(1, 6 * mm), P("Qarzdorlar", section), Spacer(1, 2 * mm),
                  table(["№", "Ism / joy", "Qarz"], debtors, [20, 120, 50], (2,))]

    out = io.BytesIO()
    SimpleDocTemplate(out, pagesize=A4, leftMargin=10 * mm, rightMargin=10 * mm,
                      topMargin=10 * mm, bottomMargin=10 * mm, title="Prime X hisobot").build(story)
    return out.getvalue()


def send_report(cid, period):
    if period not in PERIODS:
        return
    data = io.BytesIO(make_report(period))
    name = f"PrimeX_hisobot_{datetime.now(TZ):%d.%m.%Y_%H-%M}.pdf"
    data.name = name
    bot.send_document(cid, data, visible_file_name=name, caption=f"📄 Hisobot: {PERIODS[period]}")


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
                init_meta()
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


def ensure_pin():
    """Boshqa xabar pin qilingan bo'lsa, baza xabarini qayta pin qiladi."""
    with save_lock:
        if not backup["msg_id"]:
            return
        pinned = bot.get_chat(OWNER_ID).pinned_message
        if pinned and pinned.message_id == backup["msg_id"]:
            return
        try:
            bot.pin_chat_message(OWNER_ID, backup["msg_id"], disable_notification=True)
        except Exception as e:
            if "not found" not in str(e):
                raise
            backup.update(msg_id=None, force=True)


def backup_loop():
    step = 0
    while True:
        time.sleep(10)
        step += 1
        try:
            save_to_telegram()
            if step % 30 == 0:
                ensure_pin()
        except Exception as e:
            print("Saqlashda xato:", e)


def daily_report():
    """Har kuni 00:00 da (yoki server yonishi bilan) kechagi kun hisoboti."""
    today = datetime.now(TZ).date()
    row = q1("SELECT value FROM meta WHERE key='report_day'")
    if row and row["value"] == str(today):
        return
    if row:
        day = today - timedelta(days=1)
        data = io.BytesIO(make_report("1"))
        data.name = f"PrimeX_{day:%d.%m.%Y}.pdf"
        bot.send_document(OWNER_ID, data, visible_file_name=data.name,
                          caption=f"📊 Kunlik hisobot: {day:%d.%m.%Y}")
    run("INSERT OR REPLACE INTO meta(key,value) VALUES('report_day',?)", (str(today),))
    if row:
        try:
            send_backup(OWNER_ID)
        except Exception as e:
            print("Kunlik nusxa:", e)


def daily_loop():
    while True:
        try:
            daily_report()
        except Exception as e:
            print("Kunlik hisobotda xato:", e)
        time.sleep(30)


def shutdown(*args):
    try:
        save_to_telegram()
    finally:
        os._exit(0)


def send_backup(chat_id):
    with tempfile.TemporaryDirectory() as folder:
        path, _ = snapshot(folder)
        with open(path, "rb") as f:
            bot.send_document(chat_id, f, visible_file_name=f"primex_{datetime.now(TZ):%Y%m%d_%H%M}.db")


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
    backup["force"] = True
    bot.send_message(m.chat.id, "✅ Baza tiklandi.")


def app_button(path=""):
    kb = types.InlineKeyboardMarkup()
    if APP_URL:
        kb.add(types.InlineKeyboardButton("📱 Prime X ni ochish", web_app=types.WebAppInfo(APP_URL + "/app")))
    return kb


def private_admin(m):
    if m.chat.type != "private":
        return False
    if not is_admin(m.from_user.id):
        bot.send_message(m.chat.id, f"⛔ Sizga ruxsat yo'q.\nSizning ID: <code>{m.from_user.id}</code>")
        return False
    return True


@bot.message_handler(commands=["id"])
@safe
def cmd_id(m):
    bot.send_message(m.chat.id, f"Sizning ID: <code>{m.from_user.id}</code>")


@bot.message_handler(content_types=["text"])
@safe
def cmd_start(m):
    if not private_admin(m):
        return
    bot.send_message(m.chat.id, "👑 <b>Prime X</b>", reply_markup=types.ReplyKeyboardRemove())
    if APP_URL:
        bot.send_message(m.chat.id, "Hamma ish endi ilovada 👇", reply_markup=app_button())
    else:
        bot.send_message(m.chat.id, "Ilova manzili topilmadi (RENDER_EXTERNAL_URL).")


def set_menu():
    if not APP_URL:
        return
    try:
        bot.set_chat_menu_button(menu_button=types.MenuButtonWebApp(
            type="web_app", text="Prime X", web_app=types.WebAppInfo(APP_URL + "/app")))
    except Exception as e:
        print("Menyu tugmasi:", e)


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
                                 reply_markup=app_button())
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
    set_menu()
    threading.Thread(target=backup_loop, daemon=True).start()
    threading.Thread(target=daily_loop, daemon=True).start()
    threading.Thread(target=reminder_loop, daemon=True).start()
    print("Prime X Admin ishga tushdi ✅")
    bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)
