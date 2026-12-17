"""Database and business rules. Uses online Postgres when DATABASE_URL is set, else a local SQLite file."""
import hashlib
import hmac
import math
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

DB_PATH = os.environ.get("RMS_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "restaurant.db"))
RESERVATION_HOURS = 2
ROLES = ["Manager", "Cashier", "Waiter"]
MOVES_IN = ["Purchase", "Return to store", "Count correction (more)"]
MOVES_OUT = ["Kitchen use", "Waste / spoilage", "Return to supplier", "Count correction (less)"]


def now():
    try:
        return datetime.now(ZoneInfo("Africa/Nairobi")).replace(tzinfo=None)
    except Exception:
        return datetime.now()


def stamp():
    return now().strftime("%Y-%m-%d %H:%M:%S")


def secret(name):
    """Read a setting from the environment or from Streamlit secrets."""
    if os.environ.get(name):
        return os.environ[name]
    try:
        import streamlit as st
        return str(st.secrets.get(name, ""))
    except Exception:
        return ""


DATABASE_URL = secret("DATABASE_URL").strip()
ONLINE = bool(DATABASE_URL)
MIN_PIN = 6 if ONLINE else 4
IntegrityError = sqlite3.IntegrityError
_pool = None
_ready = False

if ONLINE:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool
    IntegrityError = psycopg.IntegrityError


class _Postgres:
    def __init__(self, con):
        self.con = con

    def execute(self, sql, args=()):
        return self.con.execute(sql.replace("?", "%s"), args)


@contextmanager
def connect(write=False):
    global _pool
    if ONLINE:
        if _pool is None:
            _pool = ConnectionPool(DATABASE_URL, min_size=0, max_size=5, max_idle=60, open=True,
                                   check=ConnectionPool.check_connection,
                                   kwargs={"row_factory": dict_row, "autocommit": True, "prepare_threshold": None})
        with _pool.connection() as con, con.transaction():
            # keep the restaurant in its own section, apart from the other apps sharing this database
            con.execute("SET LOCAL search_path TO restaurant")
            if write:   # one writer at a time, so two phones cannot sell the same stock
                con.execute("SELECT pg_advisory_xact_lock(727001)")
            yield _Postgres(con)
        return
    con = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    try:
        con.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield con
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def query(sql, args=()):
    with connect() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def run(sql, args=()):
    with connect(True) as c:
        c.execute(sql, args)


def _insert(c, sql, args):
    return c.execute(sql + " RETURNING id", args).fetchone()["id"]


SCHEMA = """
CREATE TABLE IF NOT EXISTS staff(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, role TEXT NOT NULL,
  pin_hash TEXT NOT NULL, salt TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS dining_tables(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, seats INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS menu(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, category TEXT NOT NULL,
  price REAL NOT NULL CHECK(price>=0), active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS stock(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, unit TEXT NOT NULL,
  qty REAL NOT NULL DEFAULT 0, reorder_level REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS recipe(menu_id INTEGER REFERENCES menu(id), stock_id INTEGER REFERENCES stock(id),
  qty REAL NOT NULL CHECK(qty>0), PRIMARY KEY(menu_id, stock_id));
CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY, table_id INTEGER REFERENCES dining_tables(id),
  staff_id INTEGER REFERENCES staff(id), status TEXT NOT NULL DEFAULT 'open', created TEXT NOT NULL,
  closed TEXT, payment TEXT, reference TEXT, total REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS order_items(id INTEGER PRIMARY KEY, order_id INTEGER REFERENCES orders(id),
  menu_id INTEGER REFERENCES menu(id), name TEXT NOT NULL, price REAL NOT NULL, qty INTEGER NOT NULL CHECK(qty>0));
CREATE TABLE IF NOT EXISTS item_usage(order_item_id INTEGER REFERENCES order_items(id), stock_id INTEGER, qty REAL);
CREATE TABLE IF NOT EXISTS reservations(id INTEGER PRIMARY KEY, table_id INTEGER REFERENCES dining_tables(id),
  customer TEXT NOT NULL, phone TEXT, party INTEGER NOT NULL, at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'booked');
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS payments(id INTEGER PRIMARY KEY, order_id INTEGER REFERENCES orders(id), phone TEXT NOT NULL,
  amount INTEGER NOT NULL, checkout_id TEXT, status TEXT NOT NULL DEFAULT 'pending', message TEXT,
  created TEXT NOT NULL, checked TEXT);
CREATE TABLE IF NOT EXISTS logins(staff_id INTEGER PRIMARY KEY, fails INTEGER NOT NULL, locked_until TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS stock_moves(id INTEGER PRIMARY KEY, stock_id INTEGER REFERENCES stock(id), at TEXT NOT NULL,
  reason TEXT NOT NULL, qty REAL NOT NULL, balance REAL NOT NULL, staff_name TEXT, note TEXT);
"""


def _hash(pin, salt):
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 100_000).hex()


def init():
    global _ready
    if ONLINE and _ready:
        return
    if ONLINE:
        schema = SCHEMA.replace("INTEGER PRIMARY KEY,", "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,")
        schema = schema.replace(" REAL ", " DOUBLE PRECISION ")
        with connect(True) as c:
            c.execute("CREATE SCHEMA IF NOT EXISTS restaurant")
            for statement in schema.split(";"):
                if statement.strip():
                    c.execute(statement)
            _seed(c)
            _migrate(c)
    else:
        con = sqlite3.connect(DB_PATH)
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(SCHEMA)
        con.close()
        with connect(True) as c:
            _seed(c)
            _migrate(c)
    _ready = True


def _migrate(c):
    """Bring a database made by the first version up to date without losing data."""
    if ONLINE:
        c.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS staff_name TEXT")
    elif "staff_name" not in [r["name"] for r in c.execute("PRAGMA table_info(orders)")]:
        c.execute("ALTER TABLE orders ADD COLUMN staff_name TEXT")
        c.execute("UPDATE orders SET staff_name=(SELECT name FROM staff WHERE staff.id=orders.staff_id)")
    for s in c.execute("SELECT * FROM stock WHERE id NOT IN (SELECT stock_id FROM stock_moves)").fetchall():
        c.execute("INSERT INTO stock_moves(stock_id,at,reason,qty,balance,staff_name) VALUES(?,?,?,?,?,?)",
                  (s["id"], stamp(), "Opening balance", s["qty"], s["qty"], "System"))


def _seed(c):
        if c.execute("SELECT COUNT(*) AS n FROM staff").fetchone()["n"]:
            return
        first_pin = secret("MANAGER_PIN") if ONLINE else "1234"
        if ONLINE and not (first_pin.isdigit() and 6 <= len(first_pin) <= 8):
            raise ValueError("Add MANAGER_PIN (6 to 8 digits) to the app's Secrets, then reload.")
        _add_staff(c, "Manager", "Manager", first_pin)
        for i in range(1, 9):
            c.execute("INSERT INTO dining_tables(name,seats) VALUES(?,?)", (f"Table {i}", 4 if i < 7 else 6))
        stock = [("Chicken", "kg", 20, 5), ("Beef", "kg", 15, 5), ("Rice", "kg", 30, 8),
                 ("Potatoes", "kg", 40, 10), ("Maize flour", "kg", 25, 5), ("Greens", "kg", 10, 3),
                 ("Soda", "bottle", 96, 24)]
        ids = {s[0]: _insert(c, "INSERT INTO stock(name,unit,qty,reorder_level) VALUES(?,?,?,?)", s)
               for s in stock}
        menu = [("Chicken & Rice", "Mains", 450, {"Chicken": .25, "Rice": .15}),
                ("Beef Stew & Ugali", "Mains", 350, {"Beef": .2, "Maize flour": .2, "Greens": .1}),
                ("Chips", "Sides", 150, {"Potatoes": .3}),
                ("Chapati", "Sides", 30, {}),
                ("Soda 300ml", "Drinks", 80, {"Soda": 1}),
                ("Tea", "Drinks", 50, {})]
        for name, cat, price, parts in menu:
            mid = _insert(c, "INSERT INTO menu(name,category,price) VALUES(?,?,?)", (name, cat, price))
            for ing, q in parts.items():
                c.execute("INSERT INTO recipe VALUES(?,?,?)", (mid, ids[ing], q))


# ---------- staff ----------
def _check_pin(pin):
    if not (pin.isdigit() and MIN_PIN <= len(pin) <= 8):
        raise ValueError(f"PIN must be {MIN_PIN} to 8 digits.")


def _add_staff(c, name, role, pin):
    _check_pin(pin)
    salt = os.urandom(16).hex()
    c.execute("INSERT INTO staff(name,role,pin_hash,salt) VALUES(?,?,?,?)", (name, role, _hash(pin, salt), salt))


def add_staff(name, role, pin):
    name = name.strip()
    if not name:
        raise ValueError("Enter a name.")
    try:
        with connect(True) as c:
            _add_staff(c, name, role, pin)
    except IntegrityError:
        raise ValueError("That name already exists.")


def login(name, pin):
    """Returns the person, or None. Five wrong PINs lock that account for 15 minutes."""
    with connect(True) as c:
        p = c.execute("SELECT * FROM staff WHERE lower(name)=lower(?) AND active=1", (name.strip(),)).fetchone()
        if not p:
            return None
        lock = c.execute("SELECT * FROM logins WHERE staff_id=?", (p["id"],)).fetchone()
        if lock and lock["locked_until"] > stamp():
            raise ValueError("Too many wrong PINs. Try again in 15 minutes.")
        if hmac.compare_digest(p["pin_hash"], _hash(pin, p["salt"])):
            c.execute("DELETE FROM logins WHERE staff_id=?", (p["id"],))
            return {k: p[k] for k in ("id", "name", "role", "salt")}
        fails = (lock["fails"] if lock and not lock["locked_until"] else 0) + 1
        until = (now() + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S") if fails >= 5 else ""
        c.execute("INSERT INTO logins VALUES(?,?,?) ON CONFLICT(staff_id) DO UPDATE SET fails=excluded.fails, "
                  "locked_until=excluded.locked_until", (p["id"], fails, until))
    return None


def update_staff(staff_id, role, active, new_pin=""):
    with connect(True) as c:
        cur = c.execute("SELECT * FROM staff WHERE id=?", (staff_id,)).fetchone()
        others = c.execute("SELECT COUNT(*) AS n FROM staff WHERE role='Manager' AND active=1 AND id<>?",
                           (staff_id,)).fetchone()["n"]
        if cur["role"] == "Manager" and not others and (role != "Manager" or not active):
            raise ValueError("Keep at least one active manager.")
        c.execute("UPDATE staff SET role=?, active=? WHERE id=?", (role, int(active), staff_id))
        if new_pin:
            _check_pin(new_pin)
            c.execute("DELETE FROM logins WHERE staff_id=?", (staff_id,))
            salt = os.urandom(16).hex()
            c.execute("UPDATE staff SET pin_hash=?, salt=? WHERE id=?", (_hash(new_pin, salt), salt, staff_id))


def delete_staff(staff_id, current_id):
    """Remove a person permanently. Their past orders keep their name."""
    if staff_id == current_id:
        raise ValueError("You cannot delete yourself. Ask another manager.")
    with connect(True) as c:
        cur = c.execute("SELECT * FROM staff WHERE id=?", (staff_id,)).fetchone()
        if not cur:
            raise ValueError("That person was already deleted.")
        if cur["role"] == "Manager" and cur["active"] and not c.execute(
                "SELECT 1 FROM staff WHERE role='Manager' AND active=1 AND id<>?", (staff_id,)).fetchone():
            raise ValueError("Keep at least one active manager.")
        c.execute("UPDATE orders SET staff_id=NULL WHERE staff_id=?", (staff_id,))
        c.execute("DELETE FROM logins WHERE staff_id=?", (staff_id,))
        c.execute("DELETE FROM staff WHERE id=?", (staff_id,))


# ---------- stock ----------
def _move(c, stock_id, qty, reason, who, note=""):
    """The only way stock changes: update the balance and write the ledger line together."""
    s = c.execute("SELECT * FROM stock WHERE id=?", (stock_id,)).fetchone()
    balance = round(s["qty"] + qty, 3)
    if balance < 0:
        raise ValueError(f"Only {s['qty']:g} {s['unit']} of {s['name']} in stock.")
    c.execute("UPDATE stock SET qty=? WHERE id=?", (balance, stock_id))
    c.execute("INSERT INTO stock_moves(stock_id,at,reason,qty,balance,staff_name,note) VALUES(?,?,?,?,?,?,?)",
              (stock_id, stamp(), reason, round(qty, 3), balance, who, note.strip()))


def record_move(stock_id, direction, reason, qty, who, note=""):
    if reason not in (MOVES_IN if direction == "In" else MOVES_OUT):
        raise ValueError("Choose a reason.")
    if round(qty, 3) <= 0:
        raise ValueError("Enter a quantity above zero.")
    with connect(True) as c:
        _move(c, stock_id, qty if direction == "In" else -qty, reason, who, note)


def add_stock(name, unit, qty, level, who):
    try:
        with connect(True) as c:
            sid = _insert(c, "INSERT INTO stock(name,unit,qty,reorder_level) VALUES(?,?,0,?)", (name, unit, level))
            _move(c, sid, qty, "Opening balance", who)
    except IntegrityError:
        raise ValueError("That name already exists.")


def stock_summary(start, end):
    """Opening, in, out and closing quantity per ingredient between two dates (inclusive)."""
    rows = query("""SELECT s.name AS "Ingredient", s.unit AS "Unit",
        COALESCE(SUM(CASE WHEN substr(m.at,1,10)<? THEN m.qty END),0) AS "Opening",
        COALESCE(SUM(CASE WHEN substr(m.at,1,10) BETWEEN ? AND ? AND m.qty>0 THEN m.qty END),0) AS "In",
        COALESCE(SUM(CASE WHEN substr(m.at,1,10) BETWEEN ? AND ? AND m.qty<0 THEN -m.qty END),0) AS "Out",
        COALESCE(SUM(CASE WHEN substr(m.at,1,10)<=? THEN m.qty END),0) AS "Closing"
        FROM stock s JOIN stock_moves m ON m.stock_id=s.id GROUP BY s.id ORDER BY s.name""",
                 (start, start, end, start, end, end))
    return [{k: round(v, 3) if isinstance(v, float) else v for k, v in r.items()} for r in rows]


# ---------- settings and M-Pesa prompts ----------
def get_settings(prefix):
    return {r["key"][len(prefix):]: r["value"] for r in query("SELECT * FROM settings")
            if r["key"].startswith(prefix)}


def save_settings(prefix, values):
    with connect(True) as c:
        for k, v in values.items():
            c.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (prefix + k, v.strip()))


def _no_pending(c, order_id):
    if c.execute("SELECT 1 FROM payments WHERE order_id=? AND status='pending'", (order_id,)).fetchone():
        raise ValueError("An M-Pesa prompt is waiting on this order. Check its status first.")


def pending_prompts():
    return query("SELECT * FROM payments WHERE status='pending' ORDER BY id")


def start_prompt(order_id, phone):
    with connect(True) as c:
        o = c.execute("SELECT * FROM orders WHERE id=? AND status='open'", (order_id,)).fetchone()
        if not o:
            raise ValueError("That order is already closed.")
        _no_pending(c, order_id)
        amount = math.ceil(o["total"] - 1e-9)
        if amount < 1:
            raise ValueError("Nothing to charge.")
        pid = _insert(c, "INSERT INTO payments(order_id,phone,amount,created) VALUES(?,?,?,?)",
                      (order_id, phone, amount, stamp()))
    return pid, amount


def prompt_sent(payment_id, checkout_id):
    run("UPDATE payments SET checkout_id=? WHERE id=?", (checkout_id, payment_id))


def prompt_note(payment_id, message):
    run("UPDATE payments SET message=? WHERE id=?", (message, payment_id))


def prompt_checked(payment_id):
    run("UPDATE payments SET checked=? WHERE id=?", (stamp(), payment_id))


def fail_prompt(payment_id, message):
    run("UPDATE payments SET status='failed', message=? WHERE id=? AND status='pending'", (message, payment_id))


def discard_prompt(payment_id):
    run("UPDATE payments SET status='discarded' WHERE id=? AND status='pending'", (payment_id,))


def confirm_prompt(payment_id):
    with connect(True) as c:
        p = c.execute("SELECT * FROM payments WHERE id=? AND status='pending'", (payment_id,)).fetchone()
        if not p:
            return
        c.execute("UPDATE payments SET status='success' WHERE id=?", (payment_id,))
        c.execute("UPDATE orders SET status='paid', closed=?, payment='M-Pesa', reference='' "
                  "WHERE id=? AND status='open'", (stamp(), p["order_id"]))


def add_mpesa_code(order_id, code):
    code = code.strip().upper()
    if not code:
        raise ValueError("Enter the M-Pesa code.")
    with connect(True) as c:
        if c.execute("SELECT 1 FROM orders WHERE reference=? AND payment='M-Pesa'", (code,)).fetchone():
            raise ValueError("That M-Pesa code has already been used.")
        c.execute("UPDATE orders SET reference=? WHERE id=? AND payment='M-Pesa'", (code, order_id))


def payment_queue():
    return query("""SELECT o.*, t.name AS tname,
        (SELECT MAX(id) FROM order_items WHERE order_id=o.id) AS last_line
        FROM orders o LEFT JOIN dining_tables t ON t.id=o.table_id WHERE o.status='open' ORDER BY o.created""")


# ---------- orders ----------
def open_order(table_id):
    if table_id is None:
        return None
    rows = query("SELECT * FROM orders WHERE table_id=? AND status='open'", (table_id,))
    return rows[0] if rows else None


def place_order(staff_id, table_id, items, order_id=None):
    """items: {menu_id: qty}. Creates or extends an order and deducts stock, all or nothing."""
    items = {m: int(q) for m, q in items.items() if int(q) > 0}
    if not items:
        raise ValueError("Add at least one item.")
    with connect(True) as c:
        if order_id is None and table_id is not None:
            row = c.execute("SELECT id FROM orders WHERE table_id=? AND status='open'", (table_id,)).fetchone()
            order_id = row["id"] if row else None
        if order_id is None:
            order_id = _insert(c, "INSERT INTO orders(table_id,staff_id,staff_name,created) VALUES(?,?,?,?)",
                               (table_id, staff_id, _name(c, staff_id), stamp()))
        elif not c.execute("SELECT 1 FROM orders WHERE id=? AND status='open'", (order_id,)).fetchone():
            raise ValueError("That order is already closed.")
        _no_pending(c, order_id)
        for menu_id, qty in items.items():
            m = c.execute("SELECT * FROM menu WHERE id=? AND active=1", (menu_id,)).fetchone()
            if not m:
                raise ValueError("A selected item is no longer on the menu.")
            line = _insert(c, "INSERT INTO order_items(order_id,menu_id,name,price,qty) VALUES(?,?,?,?,?)",
                           (order_id, menu_id, m["name"], m["price"], qty))
            for r in c.execute("SELECT r.stock_id, r.qty, s.name, s.qty AS have FROM recipe r "
                               "JOIN stock s ON s.id=r.stock_id WHERE r.menu_id=?", (menu_id,)).fetchall():
                need = r["qty"] * qty
                if r["have"] + 1e-9 < need:
                    raise ValueError(f"Not enough {r['name']} for {qty} x {m['name']}.")
                _move(c, r["stock_id"], -min(need, r["have"]), "Sale", _name(c, staff_id), f"Order #{order_id}")
                c.execute("INSERT INTO item_usage VALUES(?,?,?)", (line, r["stock_id"], need))
        _retotal(c, order_id)
    return order_id


def _name(c, staff_id):
    row = c.execute("SELECT name FROM staff WHERE id=?", (staff_id,)).fetchone()
    if not row:
        raise ValueError("Your account no longer exists.")
    return row["name"]


def _retotal(c, order_id):
    c.execute("UPDATE orders SET total=(SELECT COALESCE(SUM(price*qty),0) FROM order_items WHERE order_id=?) "
              "WHERE id=?", (order_id, order_id))


def order_lines(order_id):
    return query("SELECT * FROM order_items WHERE order_id=? ORDER BY id", (order_id,))


def pay(order_id, method, reference="", expected_total=None):
    reference = reference.strip().upper()
    if method == "M-Pesa" and not reference:
        raise ValueError("Enter the M-Pesa transaction code.")
    with connect(True) as c:
        o = c.execute("SELECT * FROM orders WHERE id=? AND status='open'", (order_id,)).fetchone()
        if not o:
            raise ValueError("That order is already closed.")
        _no_pending(c, order_id)
        if expected_total is not None and abs(o["total"] - expected_total) > .001:
            raise ValueError("The bill changed. Check the new total and try again.")
        if method == "M-Pesa" and c.execute("SELECT 1 FROM orders WHERE reference=? AND payment='M-Pesa'",
                                            (reference,)).fetchone():
            raise ValueError("That M-Pesa code has already been used.")
        c.execute("UPDATE orders SET status='paid', closed=?, payment=?, reference=? WHERE id=?",
                  (stamp(), method, reference, order_id))


def cancel_order(order_id, who="System"):
    """Cancel an unpaid order and return its ingredients to stock."""
    with connect(True) as c:
        if not c.execute("SELECT 1 FROM orders WHERE id=? AND status='open'", (order_id,)).fetchone():
            raise ValueError("Only open orders can be cancelled.")
        _no_pending(c, order_id)
        for u in c.execute("SELECT u.stock_id, u.qty FROM item_usage u JOIN order_items i ON i.id=u.order_item_id "
                           "WHERE i.order_id=?", (order_id,)).fetchall():
            _move(c, u["stock_id"], u["qty"], "Cancelled order", who, f"Order #{order_id}")
        c.execute("UPDATE orders SET status='cancelled', closed=? WHERE id=?", (stamp(), order_id))


def receipt(order_id, business, vat_rate=16):
    o = query("SELECT o.*, t.name AS tname FROM orders o LEFT JOIN dining_tables t ON t.id=o.table_id "
              "WHERE o.id=?", (order_id,))[0]
    out = [business.center(32), f"Order #{o['id']}  {o['tname'] or 'Takeaway'}", f"Served by: {o['staff_name']}",
           o["closed"] or o["created"], "-" * 32]
    for i in order_lines(order_id):
        out += [f"{i['qty']} x {i['name']}", f"{i['qty'] * i['price']:>32,.2f}"]
    out += ["-" * 32, f"{'TOTAL KES':<16}{o['total']:>16,.2f}"]
    if vat_rate:
        out.append(f"{f'incl. VAT {vat_rate}%':<16}{o['total'] * vat_rate / (100 + vat_rate):>16,.2f}")
    out += [f"Paid by: {o['payment'] or 'NOT PAID'} {o['reference'] or ''}", "Thank you!".center(32)]
    return "\n".join(out)


# ---------- reservations ----------
def reserve(table_id, customer, phone, party, at):
    if not customer.strip():
        raise ValueError("Enter the customer's name.")
    if at < now() - timedelta(minutes=5):
        raise ValueError("That time has already passed.")
    span = timedelta(hours=RESERVATION_HOURS)
    with connect(True) as c:
        t = c.execute("SELECT * FROM dining_tables WHERE id=?", (table_id,)).fetchone()
        if party > t["seats"]:
            raise ValueError(f"{t['name']} only seats {t['seats']}.")
        for r in c.execute("SELECT at FROM reservations WHERE table_id=? AND status='booked'", (table_id,)):
            if abs(datetime.fromisoformat(r["at"]) - at) < span:
                raise ValueError(f"{t['name']} is already booked near that time ({r['at'][:16]}).")
        c.execute("INSERT INTO reservations(table_id,customer,phone,party,at) VALUES(?,?,?,?,?)",
                  (table_id, customer.strip(), phone.strip(), party, at.strftime("%Y-%m-%d %H:%M:%S")))
