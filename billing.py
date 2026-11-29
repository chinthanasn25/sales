# billing.py - cart page, product search, checkout, bill history, printable bill
import sqlite3
from datetime import datetime

from flask import render_template, request, redirect, flash, session, jsonify

from helpers import get_db, get_shop_id, login_required, role_required, now_str, today_str
from products import to_number, to_int
from customers import get_customer, get_balance, customer_rows

PAYMENT_MODES = ("cash", "upi", "credit")      # same as the schema CHECK


class BillError(Exception):
    # Our own error type: the message is safe to show to the shopkeeper
    pass


# ---------- helper functions (module 8 reuses these) ----------

def merge_lines(ids, qtys):
    # Form lists -> [(product_id, qty), ...]. Same product twice is added together.
    if len(ids) != len(qtys):
        raise BillError("The cart is not valid. Please try again.")
    merged = {}
    for id_text, qty_text in zip(ids, qtys):
        if id_text.strip() == "" and qty_text.strip() == "":
            continue                                   # empty row, skip
        product_id = to_int(id_text)
        qty, error = to_number(qty_text, "Quantity", required=True)
        if product_id is None:
            raise BillError("The cart has an invalid product.")
        if error:
            raise BillError(error)
        if qty <= 0:
            raise BillError("Quantity must be more than 0.")
        merged[product_id] = round(merged.get(product_id, 0) + qty, 2)
    if not merged:
        raise BillError("The cart is empty.")
    return list(merged.items())


def next_bill_no(db, shop_id):
    # B-YYYYMMDD-0001, numbering restarts every day, separately for each shop
    prefix = "B-" + today_str().replace("-", "") + "-"        # 11 characters
    row = db.execute(
        "SELECT MAX(CAST(substr(bill_no, 12) AS INTEGER)) FROM sales "
        "WHERE shop_id = ? AND bill_no LIKE ?",
        (shop_id, prefix + "%"),
    ).fetchone()
    return prefix + str((row[0] or 0) + 1).zfill(4)


def clean_date(text):
    # "2026-1-5" -> "2026-01-05". Bad text -> None.
    try:
        return datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return None


def save_bill(db, shop_id, user_id, lines, discount, payment_mode,
              customer_id=None, order_id=None, price_overrides=None):
    # Does ALL the writes of one bill. It never commits: the caller commits or rolls back.
    # price_overrides is for trusted server code only (module 8). Never from a form.
    price_overrides = price_overrides or {}

    if payment_mode not in PAYMENT_MODES:
        raise BillError("Choose cash, upi or credit.")
    customer = None
    if customer_id is not None:
        customer = get_customer(db, shop_id, customer_id)
        if customer is None:
            raise BillError("Customer not found.")
    if payment_mode == "credit" and customer is None:
        raise BillError("Choose a customer for a credit bill.")

    # Step 1: read every product from the database, check stock, work out the prices
    priced = []
    shortages = []
    subtotal = 0
    for product_id, qty in lines:
        p = db.execute(
            "SELECT id, name, unit, cost_price, selling_price, stock_qty "
            "FROM products WHERE id = ? AND shop_id = ?",
            (product_id, shop_id),
        ).fetchone()
        if p is None:
            raise BillError("A product in the cart was not found.")
        if p["unit"] == "pcs" and qty != int(qty):
            raise BillError(p["name"] + " is sold in whole numbers only.")
        have = p["stock_qty"] or 0
        if qty > have:
            shortages.append(p["name"] + " (have " + str(have) + " " + p["unit"]
                             + ", need " + str(qty) + ")")
            continue
        price = price_overrides.get(product_id, p["selling_price"]) or 0
        line_total = round(qty * price, 2)
        subtotal += line_total
        priced.append({"id": product_id, "name": p["name"], "qty": qty, "price": price,
                       "cost": p["cost_price"] or 0, "line_total": line_total})
    if shortages:
        raise BillError("Not enough stock for: " + "; ".join(shortages) + ". Nothing was saved.")

    subtotal = round(subtotal, 2)
    discount = round(discount, 2)
    if discount > subtotal:
        raise BillError("Discount " + str(discount) + " is more than the subtotal "
                        + str(subtotal) + ".")
    total = round(subtotal - discount, 2)
    if payment_mode == "credit" and total <= 0:
        raise BillError("A credit bill must have a total above 0.")

    # Step 2: reduce stock. The WHERE part refuses to go below zero, even if
    # someone else sold the same item a moment ago.
    for line in priced:
        cur = db.execute(
            "UPDATE products SET stock_qty = ROUND(stock_qty - ?, 2) "
            "WHERE id = ? AND shop_id = ? AND ROUND(stock_qty, 2) >= ?",
            (line["qty"], line["id"], shop_id, line["qty"]),
        )
        if cur.rowcount != 1:
            raise BillError("Not enough stock for " + line["name"]
                            + ". Someone may have just sold it.")

    # Step 3: the bill. The stock UPDATE above already holds the database write lock,
    # so two bills cannot get the same bill_no.
    bill_no = next_bill_no(db, shop_id)
    cur = db.execute(
        "INSERT INTO sales (shop_id, bill_no, date_time, customer_id, subtotal, discount, "
        "total, payment_mode, user_id, order_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (shop_id, bill_no, now_str(), customer_id, subtotal, discount, total,
         payment_mode, user_id, order_id),
    )
    sale_id = cur.lastrowid

    for line in priced:
        db.execute(
            "INSERT INTO sale_items (sale_id, product_id, qty, price_at_sale, cost_at_sale, line_total) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (sale_id, line["id"], line["qty"], line["price"], line["cost"], line["line_total"]),
        )

    # Step 4: a credit bill also adds a credit entry, linked to this bill
    if payment_mode == "credit":
        db.execute(
            "INSERT INTO credit_entries (shop_id, customer_id, sale_id, type, amount, date) "
            "VALUES (?, ?, ?, 'credit', ?, ?)",
            (shop_id, customer_id, sale_id, total, today_str()),
        )
    return sale_id


def register(app):

    # ---------- /billing ----------
    @app.route("/billing")
    @login_required
    @role_required("owner", "staff")
    def billing():
        db = get_db()
        return render_template("billing.html",
                               customers=customer_rows(db, get_shop_id()),
                               payment_modes=PAYMENT_MODES)

    # ---------- /api/products/search ----------
    @app.route("/api/products/search")
    @login_required
    @role_required("owner", "staff")
    def product_search():
        db = get_db()
        shop_id = get_shop_id()
        q = request.args.get("q", "").strip()

        sql = ("SELECT id, name, unit, selling_price, stock_qty "
               "FROM products WHERE shop_id = ?")
        params = [shop_id]
        if q:
            sql += " AND name LIKE ?"
            params.append("%" + q + "%")
        sql += " ORDER BY name LIMIT 20"

        rows = db.execute(sql, params).fetchall()
        return jsonify([dict(r) for r in rows])

    # ---------- /checkout ----------
    @app.route("/checkout", methods=["POST"])
    @login_required
    @role_required("owner", "staff")
    def checkout():
        db = get_db()
        shop_id = get_shop_id()
        f = request.form

        try:
            lines = merge_lines(f.getlist("product_id"), f.getlist("qty"))

            discount, error = to_number(f.get("discount"), "Discount")
            if error:
                raise BillError(error)
            discount = discount or 0

            customer_text = f.get("customer_id", "").strip()
            customer_id = None
            if customer_text:
                customer_id = to_int(customer_text)
                if customer_id is None:
                    raise BillError("Customer not found.")

            sale_id = save_bill(db, shop_id, session["user_id"], lines, discount,
                                f.get("payment_mode", "").strip(), customer_id)
            db.commit()                      # everything saved together
        except BillError as e:
            db.rollback()                    # nothing saved
            flash(str(e), "error")
            return redirect("/billing")
        except sqlite3.Error:
            db.rollback()
            flash("Could not save the bill. Nothing was changed.", "error")
            return redirect("/billing")

        flash("Bill saved.", "success")
        return redirect("/bills/" + str(sale_id))

    # ---------- /bills ----------
    @app.route("/bills")
    @login_required
    @role_required("owner", "staff")
    def bills():
        db = get_db()
        shop_id = get_shop_id()
        raw_from = request.args.get("from", "").strip()
        raw_to = request.args.get("to", "").strip()
        date_from = clean_date(raw_from) if raw_from else ""
        date_to = clean_date(raw_to) if raw_to else ""
        if date_from is None or date_to is None:
            flash("Dates must look like 2026-11-24.", "error")
            date_from = date_to = ""
        elif date_from and date_to and date_from > date_to:
            flash("The From date is after the To date.", "error")
            date_from = date_to = ""

        where = " WHERE s.shop_id = ?"
        params = [shop_id]
        if date_from:
            where += " AND substr(s.date_time, 1, 10) >= ?"
            params.append(date_from)
        if date_to:
            where += " AND substr(s.date_time, 1, 10) <= ?"
            params.append(date_to)

        rows = db.execute(
            "SELECT s.id, s.bill_no, s.date_time, s.subtotal, s.discount, s.total, "
            "s.payment_mode, c.name AS customer_name, u.name AS cashier_name "
            "FROM sales s LEFT JOIN customers c ON c.id = s.customer_id "
            "LEFT JOIN users u ON u.id = s.user_id" + where +
            " ORDER BY s.id DESC LIMIT 200",
            params,
        ).fetchall()
        summary = db.execute(
            "SELECT COUNT(*) AS bill_count, COALESCE(SUM(s.total), 0) AS total_sales "
            "FROM sales s" + where,
            params,
        ).fetchone()

        return render_template("bills.html", bills=rows,
                               bill_count=summary["bill_count"],
                               total_sales=round(summary["total_sales"], 2),
                               date_from=date_from, date_to=date_to)

    # ---------- /bills/<id> ----------
    @app.route("/bills/<int:sale_id>")
    @login_required
    @role_required("owner", "staff")
    def bill_detail(sale_id):
        db = get_db()
        shop_id = get_shop_id()

        bill = db.execute(
            "SELECT s.*, c.name AS customer_name, c.phone AS customer_phone, "
            "u.name AS cashier_name "
            "FROM sales s LEFT JOIN customers c ON c.id = s.customer_id "
            "LEFT JOIN users u ON u.id = s.user_id "
            "WHERE s.id = ? AND s.shop_id = ?",
            (sale_id, shop_id),
        ).fetchone()
        if bill is None:
            flash("Bill not found.", "error")
            return redirect("/bills")

        items = db.execute(
            "SELECT si.qty, si.price_at_sale, si.line_total, p.name AS product_name, p.unit "
            "FROM sale_items si JOIN products p ON p.id = si.product_id "
            "WHERE si.sale_id = ? ORDER BY si.id",
            (sale_id,),
        ).fetchall()
        shop = db.execute("SELECT * FROM shops WHERE id = ?", (shop_id,)).fetchone()

        customer_balance = None
        if bill["customer_id"] is not None:
            customer_balance = get_balance(db, shop_id, bill["customer_id"])

        return render_template("bill.html", bill=bill, items=items, shop=shop,
                               customer_balance=customer_balance)
