# storefront.py - public shops, pre-booking, customer orders, owner order handling
import sqlite3
from datetime import datetime, timedelta

from flask import render_template, request, redirect, flash, session

from helpers import get_db, get_shop_id, login_required, role_required, now_str, today_str
from products import to_int
from billing import save_bill, merge_lines, BillError   # one bill logic for the whole app
from insights import markdown_prices                    # the last-day deal prices

OPEN_STATUSES = ("placed", "accepted", "packed")        # these orders reserve stock
ALL_STATUSES = ("placed", "accepted", "packed", "picked_up", "cancelled")
# The only allowed moves. Anything else is refused.
NEXT_STATUS = {
    "placed": ("accepted", "cancelled"),
    "accepted": ("packed", "cancelled"),
    "packed": ("picked_up", "cancelled"),
}
MAX_DAYS_AHEAD = 14                                     # furthest pickup date


# ---------- small helper functions ----------

def clean_date(text):
    # "2026-1-5" -> "2026-01-05". Bad text -> None.
    try:
        return datetime.strptime((text or "").strip(), "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return None


def fmt(x):
    return "%g" % round(x, 2)


def begin_write(db):
    # Take the database write lock NOW, before reading stock or reservations.
    # Two customers booking the last items at the same moment then take turns.
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")


def reserved_map(db, shop_id):
    # {product_id: quantity already promised in open orders of this shop}
    rows = db.execute(
        "SELECT oi.product_id, ROUND(SUM(oi.qty), 2) AS reserved "
        "FROM order_items oi JOIN orders o ON o.id = oi.order_id "
        "WHERE o.shop_id = ? AND o.status IN ('placed', 'accepted', 'packed') "
        "GROUP BY oi.product_id",
        (shop_id,),
    ).fetchall()
    return {r["product_id"]: r["reserved"] for r in rows}


def items_for(db, order_ids):
    # {order_id: [item, ...]} for many orders in ONE query
    if not order_ids:
        return {}
    marks = ",".join("?" * len(order_ids))             # "?,?,?" only, no user text
    rows = db.execute(
        "SELECT oi.order_id, oi.product_id, oi.qty, oi.price, "
        "ROUND(oi.qty * oi.price, 2) AS line_total, "
        "p.name AS product_name, p.unit, p.stock_qty "
        "FROM order_items oi JOIN products p ON p.id = oi.product_id "
        "WHERE oi.order_id IN (" + marks + ") ORDER BY oi.id",
        list(order_ids),
    ).fetchall()
    grouped = {}
    for r in rows:
        grouped.setdefault(r["order_id"], []).append(dict(r))
    return grouped


def price_cart(db, shop_id, lines, pickup_date):
    # Checks every line and works out prices from the DATABASE. Returns (priced, total).
    today_text = today_str()
    deals = markdown_prices(db, shop_id)               # {product_id: last-day price}
    reserved = reserved_map(db, shop_id)

    priced, problems, total = [], [], 0
    for product_id, qty in lines:
        p = db.execute(
            "SELECT id, name, unit, stock_qty, selling_price, expiry_date FROM products "
            "WHERE id = ? AND shop_id = ? AND show_online = 1",
            (product_id, shop_id),
        ).fetchone()
        if p is None:
            raise BillError("An item in your cart is not sold online by this shop.")
        if p["unit"] == "pcs" and qty != int(qty):
            raise BillError(p["name"] + " is sold in whole numbers only.")
        if p["expiry_date"]:
            if p["expiry_date"] < today_text:
                raise BillError(p["name"] + " has expired.")
            if p["expiry_date"] < pickup_date:
                raise BillError(p["name"] + " expires on " + p["expiry_date"]
                                + ", before your pickup date.")

        available = round((p["stock_qty"] or 0) - reserved.get(product_id, 0), 2)
        if qty > available:
            problems.append(p["name"] + " (only " + fmt(max(available, 0)) + " "
                            + p["unit"] + " left to book, you asked " + fmt(qty) + ")")
            continue

        price = deals.get(product_id, p["selling_price"]) or 0   # deal price if there is one
        if price <= 0:
            raise BillError(p["name"] + " has no price. Please ask the shop.")
        line_total = round(qty * price, 2)
        total += line_total
        priced.append({"product_id": product_id, "qty": qty, "price": price})
    if problems:
        raise BillError("Not enough stock for: " + "; ".join(problems) + ". Nothing was booked.")
    return priced, round(total, 2)


def find_or_create_customer(db, shop_id, user_id):
    # The shop's own 'customers' row for this app user. Made once, then reused.
    row = db.execute(
        "SELECT id FROM customers WHERE shop_id = ? AND user_id = ?", (shop_id, user_id)
    ).fetchone()
    if row:
        return row["id"]
    u = db.execute(
        "SELECT name, phone FROM users WHERE id = ? AND role = 'customer'", (user_id,)
    ).fetchone()
    if u is None:
        raise BillError("The customer account was not found.")
    cur = db.execute(
        "INSERT INTO customers (shop_id, user_id, name, phone) VALUES (?, ?, ?, ?)",
        (shop_id, user_id, u["name"], u["phone"]),
    )
    return cur.lastrowid


def make_bill_for_order(db, shop_id, staff_user_id, order, payment_mode):
    # Order -> bill. Never commits: the route commits or rolls back everything.
    items = db.execute(
        "SELECT product_id, qty, price FROM order_items WHERE order_id = ?", (order["id"],)
    ).fetchall()
    if not items:
        raise BillError("This order has no items.")
    lines = [(i["product_id"], i["qty"]) for i in items]
    booked_prices = {i["product_id"]: i["price"] for i in items}   # the price the customer saw
    customer_id = find_or_create_customer(db, shop_id, order["customer_user_id"])
    return save_bill(db, shop_id, staff_user_id, lines, 0, payment_mode,
                     customer_id=customer_id, order_id=order["id"],
                     price_overrides=booked_prices)


def register(app):

    # ---------- /shops ----------
    @app.route("/shops")
    @login_required
    def shops():
        rows = get_db().execute(
            "SELECT s.id, s.name, s.address, s.area_type, s.phone, s.open_time, s.close_time, "
            "(SELECT COUNT(*) FROM products p WHERE p.shop_id = s.id "
            " AND p.show_online = 1 AND p.stock_qty > 0) AS online_items "
            "FROM shops s WHERE s.is_public = 1 ORDER BY s.name"
        ).fetchall()
        return render_template("shops.html", shops=rows)

    # ---------- /shops/<shop_id> ----------
    @app.route("/shops/<int:shop_id>")
    @login_required
    def storefront(shop_id):
        db = get_db()
        shop = db.execute(
            "SELECT id, name, address, area_type, phone, open_time, close_time "
            "FROM shops WHERE id = ? AND is_public = 1", (shop_id,)
        ).fetchone()
        if shop is None:
            flash("Shop not found.", "error")
            return redirect("/shops")

        today = datetime.now().date()
        today_text = today.strftime("%Y-%m-%d")
        rows = db.execute(
            "SELECT p.id, p.name, p.unit, p.stock_qty, p.mrp, p.selling_price, p.expiry_date, "
            "c.name AS category_name "
            "FROM products p LEFT JOIN categories c ON c.id = p.category_id "
            "WHERE p.shop_id = ? AND p.show_online = 1 AND p.stock_qty > 0 "
            "AND (p.expiry_date IS NULL OR p.expiry_date = '' OR p.expiry_date >= ?) "
            "ORDER BY p.name",
            (shop_id, today_text),
        ).fetchall()
        deals = markdown_prices(db, shop_id)
        reserved = reserved_map(db, shop_id)

        products = []
        for r in rows:
            item = dict(r)
            deal = deals.get(r["id"])
            price_now = deal if deal is not None else r["selling_price"]
            item["markdown_price"] = deal                      # None if no deal
            item["is_last_day_deal"] = deal is not None
            item["price_to_pay"] = price_now
            item["you_save"] = (round(r["mrp"] - price_now, 2)
                                if r["mrp"] and r["mrp"] > price_now else None)
            item["available_qty"] = max(round((r["stock_qty"] or 0) - reserved.get(r["id"], 0), 2), 0)
            item["can_book"] = item["available_qty"] > 0
            exp = None
            try:
                exp = datetime.strptime(r["expiry_date"] or "", "%Y-%m-%d").date()
            except ValueError:
                pass
            item["days_left"] = (exp - today).days if exp else None
            del item["stock_qty"]                              # the shop's real stock stays private
            products.append(item)

        return render_template(
            "storefront.html", shop=shop, products=products,
            can_order=(session.get("role") == "customer"),
            min_pickup_date=today_text,
            max_pickup_date=(today + timedelta(days=MAX_DAYS_AHEAD)).strftime("%Y-%m-%d"),
        )

    # ---------- /orders/place ----------
    @app.route("/orders/place", methods=["POST"])
    @login_required
    @role_required("customer")
    def orders_place():
        db = get_db()
        f = request.form
        shop_id = to_int(f.get("shop_id"))
        back = "/shops/" + str(shop_id) if shop_id is not None else "/shops"
        try:
            if shop_id is None:
                raise BillError("Shop not found.")
            today = datetime.now().date()
            pickup_date = clean_date(f.get("pickup_date"))
            pickup_slot = f.get("pickup_slot", "").strip()
            note = f.get("note", "").strip() or None

            if pickup_date is None:
                raise BillError("Pickup date must look like 2026-11-25.")
            if pickup_date < today.strftime("%Y-%m-%d"):
                raise BillError("Pickup date cannot be in the past.")
            if pickup_date > (today + timedelta(days=MAX_DAYS_AHEAD)).strftime("%Y-%m-%d"):
                raise BillError("Pickup date can be at most " + str(MAX_DAYS_AHEAD) + " days ahead.")
            if not pickup_slot or len(pickup_slot) > 30:
                raise BillError("Choose a pickup slot.")
            if note and len(note) > 200:
                raise BillError("The note is too long (200 characters at most).")

            lines = merge_lines(f.getlist("product_id"), f.getlist("qty"))

            begin_write(db)                       # lock first, then read the reservations
            shop = db.execute(
                "SELECT id FROM shops WHERE id = ? AND is_public = 1", (shop_id,)
            ).fetchone()
            if shop is None:
                raise BillError("Shop not found.")

            priced, total = price_cart(db, shop_id, lines, pickup_date)

            cur = db.execute(
                "INSERT INTO orders (shop_id, customer_user_id, order_time, pickup_date, "
                "pickup_slot, status, note, total) VALUES (?, ?, ?, ?, ?, 'placed', ?, ?)",
                (shop_id, session["user_id"], now_str(), pickup_date, pickup_slot, note, total),
            )
            order_id = cur.lastrowid
            for line in priced:
                db.execute(
                    "INSERT INTO order_items (order_id, product_id, qty, price) "
                    "VALUES (?, ?, ?, ?)",
                    (order_id, line["product_id"], line["qty"], line["price"]),
                )
            db.commit()                           # order and items saved together
        except BillError as e:
            db.rollback()
            flash(str(e), "error")
            return redirect(back)
        except sqlite3.Error:
            db.rollback()
            flash("Could not place the order. Nothing was saved. Please try again.", "error")
            return redirect(back)

        flash("Order placed. Pay at the shop when you pick it up.", "success")
        return redirect("/orders/mine")

    # ---------- /orders/mine ----------
    @app.route("/orders/mine", methods=["GET", "POST"])
    @login_required
    @role_required("customer")
    def orders_mine():
        db = get_db()
        user_id = session["user_id"]

        if request.method == "POST":                          # cancel my own order
            order_id = to_int(request.form.get("order_id"))
            try:
                cur = db.execute(
                    "UPDATE orders SET status = 'cancelled' "
                    "WHERE id = ? AND customer_user_id = ? AND status = 'placed'",
                    (order_id, user_id),
                )
                db.commit()
                if cur.rowcount == 1:
                    flash("Order cancelled.", "success")
                else:
                    flash("This order cannot be cancelled. The shop may have accepted it.", "error")
            except sqlite3.Error:
                db.rollback()
                flash("Could not cancel. Nothing was changed.", "error")
            return redirect("/orders/mine")

        rows = db.execute(
            "SELECT o.id, o.shop_id, o.order_time, o.pickup_date, o.pickup_slot, o.status, "
            "o.note, o.total, s.name AS shop_name, s.phone AS shop_phone, "
            "s.address AS shop_address, sa.bill_no "
            "FROM orders o JOIN shops s ON s.id = o.shop_id "
            "LEFT JOIN sales sa ON sa.order_id = o.id "
            "WHERE o.customer_user_id = ? ORDER BY o.id DESC LIMIT 100",
            (user_id,),
        ).fetchall()
        grouped = items_for(db, [r["id"] for r in rows])

        orders = []
        for r in rows:
            o = dict(r)
            o["items"] = grouped.get(r["id"], [])
            for item in o["items"]:
                item.pop("stock_qty", None)                   # customers never see shop stock
            o["can_cancel"] = (r["status"] == "placed")
            orders.append(o)
        return render_template("orders_mine.html", orders=orders)

    # ---------- /shop/orders ----------
    @app.route("/shop/orders")
    @login_required
    @role_required("owner", "staff")
    def shop_orders():
        db = get_db()
        shop_id = get_shop_id()
        status = request.args.get("status", "").strip()
        if status not in ALL_STATUSES:
            status = ""

        sql = ("SELECT o.id, o.order_time, o.pickup_date, o.pickup_slot, o.status, o.note, "
               "o.total, u.name AS customer_name, u.phone AS customer_phone "
               "FROM orders o JOIN users u ON u.id = o.customer_user_id "
               "WHERE o.shop_id = ?")
        params = [shop_id]
        if status:
            sql += " AND o.status = ?"
            params.append(status)
        sql += (" ORDER BY (o.status IN ('picked_up', 'cancelled')), "
                "o.pickup_date, o.pickup_slot, o.id LIMIT 200")
        rows = db.execute(sql, params).fetchall()
        grouped = items_for(db, [r["id"] for r in rows])

        orders = []
        for r in rows:
            o = dict(r)
            o["items"] = grouped.get(r["id"], [])
            o["allowed_next"] = list(NEXT_STATUS.get(r["status"], ()))
            o["has_shortage"] = (r["status"] in OPEN_STATUSES and
                                 any(i["qty"] > (i["stock_qty"] or 0) for i in o["items"]))
            orders.append(o)

        counts = {s: 0 for s in ALL_STATUSES}
        for r in db.execute(
            "SELECT status, COUNT(*) AS n FROM orders WHERE shop_id = ? GROUP BY status",
            (shop_id,),
        ).fetchall():
            counts[r["status"]] = r["n"]

        return render_template("shop_orders.html", orders=orders, status=status,
                               statuses=ALL_STATUSES, status_counts=counts,
                               payment_modes=("cash", "upi"))

    # ---------- /shop/orders/<id>/status ----------
    @app.route("/shop/orders/<int:order_id>/status", methods=["POST"])
    @login_required
    @role_required("owner", "staff")
    def shop_order_status(order_id):
        db = get_db()
        shop_id = get_shop_id()
        new_status = request.form.get("status", "").strip()
        mode = request.form.get("payment_mode", "").strip() or "cash"
        sale_id = None
        try:
            if new_status not in ("accepted", "packed", "picked_up", "cancelled"):
                raise BillError("Choose accepted, packed, picked_up or cancelled.")
            if mode not in ("cash", "upi"):
                raise BillError("Pay at the counter: choose cash or upi.")

            begin_write(db)
            order = db.execute(
                "SELECT * FROM orders WHERE id = ? AND shop_id = ?", (order_id, shop_id)
            ).fetchone()
            if order is None:
                raise BillError("Order not found.")
            if new_status not in NEXT_STATUS.get(order["status"], ()):
                raise BillError("An order that is '" + order["status"]
                                + "' cannot be changed to '" + new_status + "'.")

            if new_status == "picked_up":
                sale_id = make_bill_for_order(db, shop_id, session["user_id"], order, mode)

            cur = db.execute(
                "UPDATE orders SET status = ? WHERE id = ? AND shop_id = ? AND status = ?",
                (new_status, order_id, shop_id, order["status"]),
            )
            if cur.rowcount != 1:
                raise BillError("The order was changed by someone else. Please check it again.")
            db.commit()                      # bill, stock, customer row and status: all or nothing
        except BillError as e:
            db.rollback()
            flash(str(e), "error")
            return redirect("/shop/orders")
        except sqlite3.Error:
            db.rollback()
            flash("Could not save. Nothing was changed.", "error")
            return redirect("/shop/orders")

        if sale_id is not None:
            flash("Order picked up. The bill is saved.", "success")
            return redirect("/bills/" + str(sale_id))
        flash("Order marked " + new_status + ".", "success")
        return redirect("/shop/orders")
