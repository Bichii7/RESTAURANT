"""Restaurant Management System. Online: deploy from GitHub. Local: streamlit run app.py"""
import io
import math
import struct
import wave
from datetime import datetime, timedelta

import pandas as pd
import streamlit as st

import db
import mpesa

BUSINESS = "My Restaurant"   # change to your restaurant's name
VAT_RATE = 16                # set to 0 if you are not VAT registered

st.set_page_config(page_title=BUSINESS, page_icon="🍽️", layout="wide")
if __file__.startswith("/mount/src") and not db.ONLINE:
    st.error("No online database set. Add DATABASE_URL to the app's Secrets (see README). "
             "Without it, sales would be lost when the app restarts.")
    st.stop()
try:
    db.init()
except ValueError as e:
    st.error(str(e))
    st.stop()
except Exception as e:
    st.error(f"Cannot reach the database. Check DATABASE_URL in Secrets. ({type(e).__name__})")
    st.stop()


def attempt(fn, *args, done="Saved", **kwargs):
    """Run an action, show the error if it fails, otherwise refresh with a message."""
    try:
        fn(*args, **kwargs)
    except ValueError as e:
        st.error(str(e))
    except db.IntegrityError:
        st.error("That name already exists.")
    else:
        st.session_state.flash = done
        st.rerun()


def table(rows, empty="Nothing here yet."):
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    else:
        st.info(empty)


def pick(label, rows, key, fmt=lambda r: r["name"]):
    by_id = {r["id"]: r for r in rows}
    chosen = st.selectbox(label, list(by_id), format_func=lambda i: fmt(by_id[i]), key=key)
    return by_id.get(chosen)


def orders_page(user):
    st.header("Orders & Billing")
    tables = db.query("SELECT * FROM dining_tables ORDER BY id")
    busy = {r["table_id"] for r in db.query("SELECT table_id FROM orders WHERE status='open'")}
    names = {0: "🥡 New takeaway"}
    names.update({t["id"]: f"{'🔴' if t['id'] in busy else '🟢'} {t['name']}" for t in tables})
    for o in db.query("SELECT id,total FROM orders WHERE status='open' AND table_id IS NULL"):
        names[-o["id"]] = f"🥡 Takeaway #{o['id']}"
    if "goto" in st.session_state:
        st.session_state.where = st.session_state.pop("goto")
    if st.session_state.get("where") not in names:
        st.session_state.where = 0
    choice = st.selectbox("Table / takeaway", list(names), format_func=names.get, key="where")
    table_id = choice if choice > 0 else None
    if choice < 0:
        order = db.query("SELECT * FROM orders WHERE id=?", (-choice,))[0]
    else:
        order = db.open_order(table_id)

    left, right = st.columns([3, 2])
    with left:
        st.subheader("Add items")
        menu = db.query("SELECT * FROM menu WHERE active=1 ORDER BY category,name")
        n = st.session_state.setdefault("form_no", 0)
        picked = {}
        with st.form(f"order{n}"):
            for cat in sorted({m["category"] for m in menu}):
                st.markdown(f"**{cat}**")
                for m in [m for m in menu if m["category"] == cat]:
                    picked[m["id"]] = st.number_input(f"{m['name']} · KES {m['price']:,.0f}", 0, 100, 0,
                                                      key=f"q{n}_{m['id']}")
            if st.form_submit_button("Send order", type="primary", width="stretch"):
                try:
                    oid = db.place_order(user["id"], table_id, picked, order["id"] if order else None)
                except ValueError as e:
                    st.error(str(e))
                else:
                    st.session_state.form_no = n + 1
                    if table_id is None:
                        st.session_state.goto = -oid
                    st.session_state.flash = "Order sent to the cashier"
                    st.rerun()
    with right:
        st.subheader("Bill")
        if not order:
            st.info("No open order here.")
        else:
            lines = db.order_lines(order["id"])
            table([{"Item": l["name"], "Qty": l["qty"], "KES": l["qty"] * l["price"]} for l in lines])
            st.metric(f"Order #{order['id']}", f"KES {order['total']:,.2f}")
            if user["role"] in ("Manager", "Cashier"):
                payment_panel(order, user)
            else:
                st.caption("🔔 The cashier has been notified of this order.")
        if user["role"] in ("Manager", "Cashier"):
            receipt_panel()


def payment_panel(order, user):
    oid = order["id"]
    waiting = [p for p in db.pending_prompts() if p["order_id"] == oid]
    if waiting:
        p = waiting[0]
        st.info(f"📲 Waiting for M-Pesa: KES {p['amount']:,} to {p['phone']}. {p['message'] or ''}")
        if st.button("Check status now", key=f"chk{oid}", width="stretch"):
            result = mpesa.check(p)
            if result == "success":
                st.session_state.last_paid = oid
            st.session_state.flash = {"success": "Payment received", "failed": "Payment failed",
                                      "pending": "No result yet"}[result]
            st.rerun()
        with st.expander("Stuck? Discard this prompt"):
            sure = st.checkbox("I checked the M-Pesa statement and no money came in", key=f"dc{oid}")
            if st.button("Discard prompt", key=f"d{oid}", disabled=not sure):
                attempt(db.discard_prompt, p["id"], done="Prompt discarded")
        return
    failed = db.query("SELECT * FROM payments WHERE order_id=? ORDER BY id DESC LIMIT 1", (oid,))
    if failed and failed[0]["status"] == "failed":
        st.error("Last M-Pesa prompt failed: " + (failed[0]["message"] or ""))
    method = st.radio("Payment", ["Cash", "M-Pesa", "Card"], horizontal=True, key=f"m{oid}")
    ref = ""
    if method == "M-Pesa":
        if mpesa.ready():
            if mpesa.config().get("env") != "Live":
                st.warning("M-Pesa is in TEST mode. Do not treat these as real payments.")
            phone = st.text_input("Customer phone", key=f"ph{oid}", placeholder="0712 345 678")
            if st.button(f"📲 Send prompt for KES {math.ceil(order['total'] - 1e-9):,}", key=f"stk{oid}",
                         type="primary", width="stretch"):
                attempt(mpesa.prompt, oid, phone, done="Prompt sent. Ask the customer to enter their PIN.")
            st.caption("Or, if the customer already paid, enter the code from the SMS:")
        else:
            st.caption("Phone prompts are not set up yet (Manager > Settings).")
        ref = st.text_input("M-Pesa code", key=f"ref{oid}")
    if st.button("Confirm payment", key=f"pay{oid}", width="stretch"):
        try:
            db.pay(oid, method, ref, order["total"])
        except ValueError as e:
            st.error(str(e))
        else:
            st.session_state.last_paid = oid
            st.rerun()
    with st.expander("Cancel order"):
        sure = st.checkbox("Yes, cancel it and return the stock", key=f"c{oid}")
        if st.button("Cancel order", key=f"x{oid}", disabled=not sure):
            attempt(db.cancel_order, oid, user["name"], done="Order cancelled")


def receipt_panel():
    last = st.session_state.get("last_paid")
    if not last:
        return
    o = db.query("SELECT * FROM orders WHERE id=?", (last,))[0]
    text = db.receipt(last, BUSINESS, VAT_RATE)
    st.success(f"Order #{last} paid")
    st.code(text, language=None)
    st.download_button("Download receipt", text, f"receipt-{last}.txt")
    if o["payment"] == "M-Pesa" and not o["reference"]:
        code = st.text_input("Add the M-Pesa code (optional, for matching your statement)", key=f"code{last}")
        if st.button("Save code", key=f"sc{last}"):
            attempt(db.add_mpesa_code, last, code)


def cashier_page(user):
    st.header("Cashier: awaiting payment")
    queue = db.payment_queue()
    if not queue:
        st.info("No orders waiting. New orders appear here by themselves.")
    for o in queue:
        with st.container(border=True):
            st.markdown(f"**Order #{o['id']} · {o['tname'] or 'Takeaway'}** · {o['staff_name']} · "
                        f"{o['created'][11:16]}")
            table([{"Item": l["name"], "Qty": l["qty"], "KES": l["qty"] * l["price"]}
                   for l in db.order_lines(o["id"])])
            st.metric("To pay", f"KES {o['total']:,.2f}")
            payment_panel(o, user)
    receipt_panel()


@st.cache_data
def beep():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"".join(struct.pack("<h", int(12000 * math.sin(2 * math.pi * 880 * n / 8000)))
                               for n in range(3200)))
    return buf.getvalue()


@st.fragment(run_every="10s" if db.ONLINE else "5s")
def cashier_watch(page):
    """Runs every few seconds on cashier and manager screens: alerts and M-Pesa results."""
    for p in db.pending_prompts():
        last = p["checked"] or p["created"]
        if (db.now() - datetime.fromisoformat(last)).total_seconds() >= 15:
            if mpesa.check(p) == "success":
                st.session_state.last_paid = p["order_id"]
                st.session_state.setdefault("alerts", []).append(f"✅ M-Pesa received for order #{p['order_id']}")
            break   # one network check per refresh
    queue = db.payment_queue()
    now_open = {o["id"]: o["last_line"] for o in queue}
    seen = st.session_state.get("seen")
    st.session_state.seen = now_open
    alerts = st.session_state.setdefault("alerts", [])
    new = [o for o in queue if seen is not None and seen.get(o["id"]) != o["last_line"]]
    for o in new:
        alerts.append(f"🔔 Order #{o['id']} · {o['tname'] or 'Takeaway'} · KES {o['total']:,.0f}: confirm payment")
    if page == "Cashier" and seen is not None and seen != now_open:
        st.rerun(scope="app")   # redraw the list, then show the alerts
    if any(m.startswith("🔔") for m in alerts):
        st.audio(beep(), format="audio/wav", autoplay=True)
    while alerts:
        st.toast(alerts.pop(0), duration="long")
    if queue and page != "Cashier":
        st.warning(f"🔔 {len(queue)} order(s) awaiting payment")
        if st.button("Open cashier", key="open_cashier"):
            st.session_state.goto_page = "Cashier"
            st.rerun(scope="app")


def tables_page(user):
    st.header("Tables & Reservations")
    tables = db.query("SELECT * FROM dining_tables ORDER BY id")
    busy = {r["table_id"] for r in db.query("SELECT table_id FROM orders WHERE status='open'")}
    soon = db.now() + timedelta(hours=db.RESERVATION_HOURS)
    booked = db.query("SELECT r.*, t.name AS tname FROM reservations r JOIN dining_tables t ON t.id=r.table_id "
                      "WHERE r.status='booked' ORDER BY r.at")
    due = {r["table_id"] for r in booked if datetime.fromisoformat(r["at"]) <= soon}
    table([{"Table": t["name"], "Seats": t["seats"],
            "Status": "🔴 Occupied" if t["id"] in busy else "🟡 Reserved" if t["id"] in due else "🟢 Free"}
           for t in tables])

    st.subheader("New reservation")
    start = db.now() + timedelta(hours=1)
    st.session_state.res_day = st.session_state.get("res_day", start.date())
    st.session_state.res_time = st.session_state.get("res_time", start.time().replace(second=0, microsecond=0))
    with st.form("res", clear_on_submit=False):
        t = pick("Table", tables, "res_table", lambda r: f"{r['name']} ({r['seats']} seats)")
        name = st.text_input("Customer name")
        phone = st.text_input("Phone")
        party = st.number_input("Guests", 1, 30, 2)
        day = st.date_input("Date", key="res_day")
        at = st.time_input("Time", key="res_time")
        if st.form_submit_button("Book table"):
            attempt(db.reserve, t["id"], name, phone, party, datetime.combine(day, at), done="Table booked")

    if user["role"] == "Manager":
        with st.expander("Add a table"):
            with st.form("add_table", clear_on_submit=True):
                new = st.text_input("Table name")
                seats = st.number_input("Seats", 1, 30, 4)
                if st.form_submit_button("Add") and new.strip():
                    attempt(db.run, "INSERT INTO dining_tables(name,seats) VALUES(?,?)", (new.strip(), seats))
    st.subheader("Bookings")
    if not booked:
        st.info("No upcoming bookings.")
        return
    r = pick("Booking", booked, "booking",
             lambda r: f"{r['at'][:16]} · {r['tname']} · {r['customer']} ({r['party']}) {r['phone'] or ''}")
    a, b = st.columns(2)
    if a.button("Guest arrived", width="stretch"):
        attempt(db.run, "UPDATE reservations SET status='seated' WHERE id=?", (r["id"],))
    if b.button("Cancel booking", width="stretch"):
        attempt(db.run, "UPDATE reservations SET status='cancelled' WHERE id=?", (r["id"],))


def menu_stock_page(user):
    st.header("Menu & Stock")
    stock = db.query("SELECT * FROM stock ORDER BY name")
    low = [s["name"] for s in stock if s["qty"] <= s["reorder_level"]]
    if low:
        st.warning("Running low: " + ", ".join(low))
    t1, moves, t2, t3 = st.tabs(["Stock", "In / Out", "Menu", "Recipes"])
    with t1:
        table([{"Ingredient": s["name"], "In stock": s["qty"], "Unit": s["unit"],
                "Reorder at": s["reorder_level"]} for s in stock])
        if stock:
            s = pick("Change reorder level", stock, "rl", lambda r: f"{r['name']} ({r['unit']})")
            with st.form(f"level{s['id']}"):
                level = st.number_input("Reorder level", 0.0, value=float(s["reorder_level"]))
                if st.form_submit_button("Save level"):
                    attempt(db.run, "UPDATE stock SET reorder_level=? WHERE id=?", (level, s["id"]))
        with st.form("new_stock", clear_on_submit=True):
            name = st.text_input("New ingredient")
            unit = st.selectbox("Unit", ["kg", "litre", "piece", "bottle", "packet"])
            qty = st.number_input("Opening quantity", 0.0)
            level = st.number_input("Reorder level", 0.0)
            if st.form_submit_button("Add ingredient") and name.strip():
                attempt(db.add_stock, name.strip(), unit, qty, level, user["name"])
    with moves:
        movements_tab(user, stock)
    menu = db.query("SELECT * FROM menu ORDER BY category,name")
    with t2:
        table([{"Item": m["name"], "Category": m["category"], "Price": m["price"],
                "On menu": bool(m["active"])} for m in menu])
        if menu:
            m = pick("Edit item", menu, "em")
            with st.form(f"edit{m['id']}"):
                price = st.number_input("Price (KES)", 0.0, value=float(m["price"]), step=10.0)
                active = st.checkbox("On menu", bool(m["active"]))
                if st.form_submit_button("Save item"):
                    attempt(db.run, "UPDATE menu SET price=?, active=? WHERE id=?", (price, int(active), m["id"]))
        with st.form("new_item", clear_on_submit=True):
            name = st.text_input("New menu item")
            cat = st.selectbox("Category", ["Mains", "Sides", "Drinks", "Breakfast", "Desserts"])
            price = st.number_input("Price (KES)", 0.0, step=10.0)
            if st.form_submit_button("Add item") and name.strip():
                attempt(db.run, "INSERT INTO menu(name,category,price) VALUES(?,?,?)", (name.strip(), cat, price))
    with t3:
        st.caption("How much of each ingredient one portion uses. Stock is deducted when an order is sent.")
        if menu and stock:
            m = pick("Menu item", menu, "rm")
            table(db.query('SELECT s.name AS "Ingredient", r.qty AS "Quantity", s.unit AS "Unit" FROM recipe r '
                           "JOIN stock s ON s.id=r.stock_id WHERE r.menu_id=?", (m["id"],)),
                  "No ingredients linked.")
            with st.form("recipe", clear_on_submit=True):
                s = pick("Ingredient", stock, "ri", lambda r: f"{r['name']} ({r['unit']})")
                qty = st.number_input("Quantity per portion (0 removes it)", 0.0, step=0.05, format="%.3f")
                if st.form_submit_button("Save recipe line"):
                    if qty:
                        attempt(db.run, "INSERT INTO recipe VALUES(?,?,?) ON CONFLICT(menu_id,stock_id) "
                                        "DO UPDATE SET qty=excluded.qty", (m["id"], s["id"], qty))
                    else:
                        attempt(db.run, "DELETE FROM recipe WHERE menu_id=? AND stock_id=?", (m["id"], s["id"]))


def movements_tab(user, stock):
    if not stock:
        st.info("Add an ingredient first.")
        return
    direction = st.radio("Movement", ["In", "Out"], horizontal=True, key="dir")
    with st.form(f"move{direction}", clear_on_submit=True):
        s = pick("Ingredient", stock, f"mi{direction}", lambda r: f"{r['name']} ({r['unit']})")
        reason = st.selectbox("Reason", db.MOVES_IN if direction == "In" else db.MOVES_OUT)
        qty = st.number_input("Quantity", 0.0, step=1.0)
        note = st.text_input("Note (supplier, receipt number, why)")
        if st.form_submit_button(f"Record stock {direction.lower()}", type="primary"):
            attempt(db.record_move, s["id"], direction, reason, qty, user["name"], note)
    st.caption("Sales and cancelled orders are recorded automatically.")
    a, b = st.columns(2)
    start = str(a.date_input("From", db.now().date() - timedelta(days=6), key="mfrom"))
    end = str(b.date_input("To", db.now().date(), key="mto"))
    st.subheader("Summary")
    table(db.stock_summary(start, end))
    st.subheader("Every movement")
    rows = db.query('SELECT m.at AS "When", s.name AS "Ingredient", m.reason AS "Reason", m.qty AS "Change", '
                    'm.balance AS "Balance", s.unit AS "Unit", m.staff_name AS "By", m.note AS "Note" '
                    'FROM stock_moves m JOIN stock s ON s.id=m.stock_id '
                    'WHERE substr(m.at,1,10) BETWEEN ? AND ? ORDER BY m.id DESC', (start, end))
    table(rows, "No movements in this period.")
    if rows:
        st.download_button("Download movements CSV", pd.DataFrame(rows).to_csv(index=False), "stock-movements.csv")


def settings_page(user):
    st.header("Settings: M-Pesa prompts")
    st.caption("Keys come from developer.safaricom.co.ke (Daraja). Blank secret fields keep the saved value.")
    c = mpesa.config()
    with st.form("mpesa"):
        envs, types = list(mpesa.HOSTS), ["Paybill", "Till (Buy Goods)"]
        env = st.selectbox("Mode", envs, index=envs.index(c.get("env", envs[0])))
        kind = st.selectbox("Account type", types, index=types.index(c.get("type", types[0])))
        short = st.text_input("Business shortcode (for a till: the store / head office number)", c.get("shortcode", ""))
        till = st.text_input("Till number (tills only)", c.get("till", ""))
        secrets = {k: st.text_input(label + (" ✓ saved" if c.get(k) else ""), type="password")
                   for k, label in (("key", "Consumer key"), ("secret", "Consumer secret"), ("passkey", "Passkey"))}
        callback = st.text_input("Callback URL (required by Safaricom, must start with https://)",
                                 c.get("callback", "https://example.com/mpesa/callback"))
        if st.form_submit_button("Save M-Pesa settings"):
            values = {"env": env, "type": kind, "shortcode": short, "till": till, "callback": callback}
            values.update({k: v for k, v in secrets.items() if v.strip()})
            attempt(db.save_settings, "mpesa_", values)
    st.write("Status: " + ("✅ ready" if mpesa.ready() else "⚠️ not set up"))


def staff_reports_page(user):
    st.header("Staff & Sales Reports")
    t1, t2 = st.tabs(["Sales", "Staff"])
    with t1:
        today = db.now().date()
        a, b = st.columns(2)
        start = a.date_input("From", today - timedelta(days=6))
        end = b.date_input("To", today)
        rows = db.query('SELECT o.id AS "Order", o.closed AS "Paid", o.staff_name AS "Staff", o.payment AS "Method", '
                        'o.reference AS "Reference", o.total AS "KES" FROM orders o '
                        "WHERE o.status='paid' AND substr(o.closed,1,10) BETWEEN ? AND ? ORDER BY o.closed",
                        (str(start), str(end)))
        if not rows:
            st.info("No paid orders in this period.")
        else:
            df = pd.DataFrame(rows)
            x, y, z = st.columns(3)
            x.metric("Sales (KES)", f"{df.KES.sum():,.0f}")
            y.metric("Orders", len(df))
            z.metric("Average bill", f"{df.KES.mean():,.0f}")
            st.subheader("By day")
            st.bar_chart(df.assign(Day=df.Paid.str[:10]).groupby("Day").KES.sum())
            for title, col in (("By staff", "Staff"), ("By payment method", "Method")):
                st.subheader(title)
                st.dataframe(df.groupby(col).KES.agg(["count", "sum"]), width="stretch")
            st.subheader("Best sellers")
            table(db.query('SELECT i.name AS "Item", SUM(i.qty) AS "Sold", SUM(i.qty*i.price) AS "KES" '
                           'FROM order_items i JOIN orders o ON o.id=i.order_id '
                           "WHERE o.status='paid' AND substr(o.closed,1,10) BETWEEN ? AND ? "
                           'GROUP BY i.name ORDER BY 2 DESC', (str(start), str(end))))
            st.download_button("Download CSV", df.to_csv(index=False), "sales.csv")
    with t2:
        staff = db.query("SELECT id,name,role,active FROM staff ORDER BY name")
        table([{"Name": s["name"], "Role": s["role"], "Active": bool(s["active"])} for s in staff])
        with st.form("new_staff", clear_on_submit=True):
            name = st.text_input("Name")
            role = st.selectbox("Role", db.ROLES, index=2)
            pin = st.text_input(f"PIN ({db.MIN_PIN}-8 digits)", type="password")
            if st.form_submit_button("Add staff"):
                attempt(db.add_staff, name, role, pin)
        s = pick("Edit staff member", staff, "es")
        with st.form(f"staff{s['id']}", clear_on_submit=True):
            role = st.selectbox("Role", db.ROLES, index=db.ROLES.index(s["role"]))
            active = st.checkbox("Active", bool(s["active"]))
            pin = st.text_input("New PIN (blank keeps current)", type="password")
            if st.form_submit_button("Save changes"):
                attempt(db.update_staff, s["id"], role, active, pin)
        with st.container(border=True):
            st.markdown(f"**Delete {s['name']} permanently**")
            if s["id"] == user["id"]:
                st.caption("You cannot delete your own account.")
            else:
                sure = st.checkbox("Yes, delete completely. Past sales keep their name.", key=f"sure{s['id']}")
                if st.button("Delete staff member", key=f"del{s['id']}", disabled=not sure):
                    attempt(db.delete_staff, s["id"], user["id"], done=f"{s['name']} deleted")


if "user" not in st.session_state:
    st.title(f"🍽️ {BUSINESS}")
    with st.form("login"):
        name = st.text_input("Name")
        pin = st.text_input("PIN", type="password")
        if st.form_submit_button("Sign in", type="primary"):
            try:
                found = db.login(name, pin)
            except ValueError as e:
                st.error(str(e))
            else:
                if found:
                    st.session_state.user = found
                    st.rerun()
                st.error("Wrong name or PIN.")
    st.stop()

# Re-read the signed-in person each run so deletion and role changes apply at once
me = st.session_state.user
current = db.query("SELECT id,name,role FROM staff WHERE id=? AND name=? AND active=1", (me["id"], me["name"]))
if current and db.query("SELECT salt FROM staff WHERE id=?", (me["id"],))[0]["salt"] != me["salt"]:
    current = []
if not current:
    st.session_state.clear()
    st.rerun()
user = current[0]

pages = {"Orders": orders_page, "Tables": tables_page}
if user["role"] == "Cashier":
    pages = {"Cashier": cashier_page, **pages}
elif user["role"] == "Manager":
    pages = {"Orders": orders_page, "Cashier": cashier_page, "Tables": tables_page,
             "Menu & Stock": menu_stock_page, "Staff & Reports": staff_reports_page, "Settings": settings_page}

with st.sidebar:
    st.write(f"**{user['name']}** · {user['role']}")
    if st.button("Refresh", width="stretch"):
        st.rerun()
    if st.button("Sign out", width="stretch"):
        st.session_state.clear()
        st.rerun()

if "goto_page" in st.session_state:
    st.session_state.page = st.session_state.pop("goto_page")
if st.session_state.get("page") not in pages:
    st.session_state.page = next(iter(pages))
page = st.radio("Page", list(pages), horizontal=True, label_visibility="collapsed", key="page")
if "flash" in st.session_state:
    st.toast(st.session_state.pop("flash"))
if user["role"] in ("Manager", "Cashier"):
    cashier_watch(page)
pages[page](user)
