# customers.py - customers, credit ledger, dues
import sqlite3
from datetime import datetime, timedelta

from flask import render_template, request, redirect, flash

from helpers import get_db, get_shop_id, login_required, role_required, today_str
from products import to_number, to_int, PHONE_PATTERN   # reuse the input checks

# Balance = credit minus payment. ONE definition, also used by billing (module 5).
BALANCE_EXPR = (
    "ROUND(COALESCE(SUM(CASE e.type WHEN 'credit' THEN e.amount "
    "WHEN 'payment' THEN -e.amount END), 0), 2)"
)


# ---------- small helper functions ----------

def get_balance(db, shop_id, customer_id):
    # Current credit balance of one customer in this shop
    row = db.execute(
        "SELECT " + BALANCE_EXPR + " FROM credit_entries e "
        "WHERE e.shop_id = ? AND e.customer_id = ?",
        (shop_id, customer_id),
    ).fetchone()
    return round(row[0], 2)


def get_customer(db, shop_id, customer_id):
    # Returns the customer only if he or she belongs to THIS shop
    return db.execute(
        "SELECT * FROM customers WHERE id = ? AND shop_id = ?", (customer_id, shop_id)
    ).fetchone()


def customer_rows(db, shop_id, q=""):
    # All customers of this shop with their balance, optional search
    sql = (
        "SELECT c.id, c.name, c.phone, c.address, c.user_id, "
        + BALANCE_EXPR + " AS balance "
        "FROM customers c LEFT JOIN credit_entries e "
        "ON e.customer_id = c.id AND e.shop_id = c.shop_id "
        "WHERE c.shop_id = ?"
    )
    params = [shop_id]
    if q:
        sql += " AND (c.name LIKE ? OR c.phone LIKE ?)"
        params += ["%" + q + "%", "%" + q + "%"]
    sql += " GROUP BY c.id ORDER BY c.name"
    return db.execute(sql, params).fetchall()


def read_customer_form(db, shop_id, own_id=0):
    # Reads and checks the add/edit form. Returns (values, error).
    name = request.form.get("name", "").strip()
    phone = request.form.get("phone", "").strip() or None
    address = request.form.get("address", "").strip() or None

    if not name:
        return None, "Customer name is required."
    if phone and not PHONE_PATTERN.match(phone):
        return None, "Phone can have only digits, +, - and spaces (6 to 15 characters)."
    if phone and db.execute(
        "SELECT id FROM customers WHERE shop_id = ? AND phone = ? AND id != ?",
        (shop_id, phone, own_id),
    ).fetchone():
        return None, "Another customer already has that phone number."
    return {"name": name, "phone": phone, "address": address}, None


def register(app):

    # ---------- /customers ----------
    @app.route("/customers")
    @login_required
    @role_required("owner", "staff")
    def customers():
        q = request.args.get("q", "").strip()
        rows = customer_rows(get_db(), get_shop_id(), q)
        return render_template("customers.html", customers=rows, q=q)

    # ---------- /customers/add ----------
    @app.route("/customers/add", methods=["POST"])
    @login_required
    @role_required("owner", "staff")
    def customer_add():
        db = get_db()
        shop_id = get_shop_id()
        v, error = read_customer_form(db, shop_id)
        if error:
            flash(error, "error")
            return redirect("/customers")

        db.execute(
            "INSERT INTO customers (shop_id, name, phone, address) VALUES (?, ?, ?, ?)",
            (shop_id, v["name"], v["phone"], v["address"]),
        )
        db.commit()
        flash("Customer added.", "success")
        return redirect("/customers")

    # ---------- /customers/<id>/edit ----------
    @app.route("/customers/<int:customer_id>/edit", methods=["POST"])
    @login_required
    @role_required("owner", "staff")
    def customer_edit(customer_id):
        db = get_db()
        shop_id = get_shop_id()
        if get_customer(db, shop_id, customer_id) is None:
            flash("Customer not found.", "error")
            return redirect("/customers")

        v, error = read_customer_form(db, shop_id, own_id=customer_id)
        if error:
            flash(error, "error")
            return redirect("/customers")

        db.execute(
            "UPDATE customers SET name = ?, phone = ?, address = ? "
            "WHERE id = ? AND shop_id = ?",
            (v["name"], v["phone"], v["address"], customer_id, shop_id),
        )
        db.commit()
        flash("Customer updated.", "success")
        return redirect("/customers")

    # ---------- /credit ----------
    @app.route("/credit", methods=["GET", "POST"])
    @login_required
    @role_required("owner", "staff")
    def credit():
        db = get_db()
        shop_id = get_shop_id()

        if request.method == "POST":
            customer_id = to_int(request.form.get("customer_id"))
            entry_type = request.form.get("type", "").strip()
            amount, amount_error = to_number(request.form.get("amount"), "Amount", required=True)
            customer = get_customer(db, shop_id, customer_id)

            error = None
            balance = 0
            if customer is None:
                error = "Customer not found."
            elif entry_type not in ("credit", "payment"):
                error = "Choose credit or payment."
            elif amount_error:
                error = amount_error
            elif amount <= 0:
                error = "Amount must be more than 0."
            elif entry_type == "payment":
                balance = get_balance(db, shop_id, customer_id)
                if amount > balance:
                    error = ("Payment " + str(amount) + " is more than the balance "
                             + str(balance) + ".")
            if error:
                flash(error, "error")
                if customer is not None:
                    return redirect("/credit?customer_id=" + str(customer_id))
                return redirect("/credit")

            try:
                db.execute(
                    "INSERT INTO credit_entries (shop_id, customer_id, sale_id, type, amount, date) "
                    "VALUES (?, ?, NULL, ?, ?, ?)",          # sale_id is empty: not from a bill
                    (shop_id, customer_id, entry_type, amount, today_str()),
                )
                db.commit()
            except sqlite3.Error:
                db.rollback()
                flash("Could not save. Nothing was changed.", "error")
                return redirect("/credit?customer_id=" + str(customer_id))

            new_balance = get_balance(db, shop_id, customer_id)
            word = "Credit given" if entry_type == "credit" else "Payment received"
            flash(word + ": " + str(amount) + ". New balance of " + customer["name"]
                  + " is " + str(new_balance) + ".", "success")
            return redirect("/credit?customer_id=" + str(customer_id))

        # ---- GET ----
        selected = None
        selected_balance = 0
        entries = []
        wanted_id = to_int(request.args.get("customer_id"))
        if wanted_id is not None:
            selected = get_customer(db, shop_id, wanted_id)
        if selected is not None:
            selected_balance = get_balance(db, shop_id, wanted_id)
            entries = db.execute(
                "SELECT e.id, e.type, e.amount, e.date, e.sale_id, s.bill_no "
                "FROM credit_entries e LEFT JOIN sales s ON s.id = e.sale_id "
                "WHERE e.shop_id = ? AND e.customer_id = ? ORDER BY e.id DESC",
                (shop_id, wanted_id),
            ).fetchall()

        return render_template(
            "credit.html",
            customers=customer_rows(db, shop_id),
            selected=selected,
            selected_balance=selected_balance,
            entries=entries,
        )

    # ---------- /dues ----------
    @app.route("/dues")
    @login_required
    @role_required("owner", "staff")
    def dues():
        db = get_db()
        shop_id = get_shop_id()
        today = today_str()
        limit = (datetime.now() + timedelta(days=5)).strftime("%Y-%m-%d")

        # holidays is shared by all shops, so it has no shop_id
        upcoming = db.execute(
            "SELECT date, name, kind FROM holidays WHERE date >= ? AND date <= ? ORDER BY date",
            (today, limit),
        ).fetchall()
        upcoming_holiday = upcoming[0] if upcoming else None    # None if table empty

        rows = db.execute(
            "SELECT c.id, c.name, c.phone, " + BALANCE_EXPR + " AS balance, "
            "MAX(CASE WHEN e.type = 'payment' THEN e.date END) AS last_payment_date "
            "FROM customers c JOIN credit_entries e "
            "ON e.customer_id = c.id AND e.shop_id = c.shop_id "
            "WHERE c.shop_id = ? GROUP BY c.id "
            "HAVING balance > 0 ORDER BY balance DESC",
            (shop_id,),
        ).fetchall()

        dues_list = []
        total_due = 0
        for r in rows:
            item = dict(r)                       # a normal dict, so we can add keys
            if upcoming_holiday is not None:
                item["collect_now"] = True
                item["reason"] = ("Collect before " + upcoming_holiday["name"]
                                  + " on " + upcoming_holiday["date"])
            else:
                item["collect_now"] = False
                item["reason"] = None
            total_due += item["balance"]
            dues_list.append(item)

        return render_template(
            "dues.html",
            dues=dues_list,
            total_due=round(total_due, 2),
            upcoming_holiday=upcoming_holiday,
        )
