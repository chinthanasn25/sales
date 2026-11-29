# auth.py - register, login, logout, dashboard, shop profile, staff
import sqlite3
from datetime import datetime, timedelta

from flask import render_template, request, redirect, session, flash
from werkzeug.security import generate_password_hash, check_password_hash

from helpers import get_db, get_shop_id, login_required, role_required, now_str, today_str

AREA_TYPES = ("office_pg", "family", "market_temple")   # same as the schema CHECK


def register(app):

    # ---------- /register ----------
    @app.route("/register", methods=["GET", "POST"], endpoint="register")
    def register_page():
        if request.method == "GET":
            return render_template("register.html", error=None, form={})

        name = request.form.get("name", "").strip()
        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "")
        phone = request.form.get("phone", "").strip()
        role = request.form.get("role", "").strip()
        shop_name = request.form.get("shop_name", "").strip()

        error = None
        if not name or not username or not password:
            error = "Name, username and password are required."
        elif len(password) < 6:
            error = "Password must be at least 6 characters."
        elif role not in ("owner", "customer"):      # staff can never self-register
            error = "Choose owner or customer."
        elif role == "owner" and not shop_name:
            error = "Shop name is required for an owner."
        if error:
            return render_template("register.html", error=error, form=request.form)

        db = get_db()
        password_hash = generate_password_hash(password)   # never store the password
        try:
            shop_id = None                                  # customers have no shop
            if role == "owner":
                cur = db.execute(
                    "INSERT INTO shops (name, phone) VALUES (?, ?)",
                    (shop_name, phone or None),
                )
                shop_id = cur.lastrowid                     # id of the new shop
            db.execute(
                "INSERT INTO users (shop_id, name, username, password_hash, role, phone, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (shop_id, name, username, password_hash, role, phone or None, now_str()),
            )
            db.commit()                                     # shop and user saved together
        except sqlite3.IntegrityError:                      # username already exists
            db.rollback()                                   # undo the shop row too
            return render_template("register.html", error="That username is already taken.",
                                   form=request.form)

        flash("Account created. Please log in.")
        return redirect("/login")

    # ---------- /login ----------
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "GET":
            return render_template("login.html", error=None)

        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "")

        user = get_db().execute(
            "SELECT * FROM users WHERE username = ?", (username,)
        ).fetchone()

        # same message for wrong username and wrong password
        if user is None or not check_password_hash(user["password_hash"], password):
            return render_template("login.html", error="Wrong username or password.")

        session.clear()                       # drop any old session first
        session["user_id"] = user["id"]
        session["name"] = user["name"]
        session["role"] = user["role"]
        session["shop_id"] = user["shop_id"]  # None for customers

        if user["role"] == "customer":
            return redirect("/shops")
        return redirect("/dashboard")

    # ---------- /logout ----------
    @app.route("/logout")
    def logout():
        session.clear()
        return redirect("/login")

    # ---------- /dashboard ----------
    @app.route("/dashboard")
    @login_required
    def dashboard():
        if session.get("role") == "customer":
            return redirect("/shops")

        db = get_db()
        shop_id = get_shop_id()
        today = today_str()
        soon = (datetime.now() + timedelta(days=7)).strftime("%Y-%m-%d")

        shop = db.execute("SELECT * FROM shops WHERE id = ?", (shop_id,)).fetchone()

        sales = db.execute(
            "SELECT COUNT(*) AS bills, COALESCE(SUM(total), 0) AS total "
            "FROM sales WHERE shop_id = ? AND substr(date_time, 1, 10) = ?",
            (shop_id, today),
        ).fetchone()

        low_stock_count = db.execute(
            "SELECT COUNT(*) FROM products "
            "WHERE shop_id = ? AND reorder_level > 0 AND stock_qty <= reorder_level",
            (shop_id,),
        ).fetchone()[0]

        expiring_count = db.execute(
            "SELECT COUNT(*) FROM products "
            "WHERE shop_id = ? AND expiry_date IS NOT NULL AND expiry_date != '' "
            "AND expiry_date <= ?",
            (shop_id, soon),
        ).fetchone()[0]

        pending_credit = db.execute(
            "SELECT COALESCE(SUM(CASE WHEN type = 'credit' THEN amount ELSE -amount END), 0) "
            "FROM credit_entries WHERE shop_id = ?",
            (shop_id,),
        ).fetchone()[0]

        return render_template(
            "dashboard.html",
            shop=shop,
            today_bills=sales["bills"],
            today_total=sales["total"],
            low_stock_count=low_stock_count,
            expiring_count=expiring_count,
            pending_credit=pending_credit,
        )

    # ---------- /shop (owner only) ----------
    @app.route("/shop", methods=["GET", "POST"])
    @login_required
    @role_required("owner")
    def shop():
        db = get_db()
        shop_id = get_shop_id()

        if request.method == "POST":
            name = request.form.get("name", "").strip()
            address = request.form.get("address", "").strip() or None
            area_type = request.form.get("area_type", "").strip() or None
            phone = request.form.get("phone", "").strip() or None
            gst_no = request.form.get("gst_no", "").strip() or None
            is_public = 1 if request.form.get("is_public") == "1" else 0
            open_time = request.form.get("open_time", "").strip() or None
            close_time = request.form.get("close_time", "").strip() or None

            error = None
            if not name:
                error = "Shop name is required."
            elif area_type is not None and area_type not in AREA_TYPES:
                error = "Choose a valid area type."
            if error:
                return render_template("shop.html", shop=request.form, error=error)

            db.execute(
                "UPDATE shops SET name = ?, address = ?, area_type = ?, phone = ?, "
                "gst_no = ?, is_public = ?, open_time = ?, close_time = ? WHERE id = ?",
                (name, address, area_type, phone, gst_no, is_public,
                 open_time, close_time, shop_id),
            )
            db.commit()
            flash("Shop profile saved.")
            return redirect("/shop")

        shop_row = db.execute("SELECT * FROM shops WHERE id = ?", (shop_id,)).fetchone()
        return render_template("shop.html", shop=shop_row, error=None)

    # ---------- /staff (owner only) ----------
    @app.route("/staff", methods=["GET", "POST"])
    @login_required
    @role_required("owner")
    def staff():
        db = get_db()
        shop_id = get_shop_id()
        error = None

        if request.method == "POST":
            name = request.form.get("name", "").strip()
            username = request.form.get("username", "").strip().lower()
            password = request.form.get("password", "")
            phone = request.form.get("phone", "").strip() or None

            if not name or not username or not password:
                error = "Name, username and password are required."
            elif len(password) < 6:
                error = "Password must be at least 6 characters."
            else:
                try:
                    db.execute(
                        "INSERT INTO users (shop_id, name, username, password_hash, role, phone, created_at) "
                        "VALUES (?, ?, ?, ?, 'staff', ?, ?)",
                        (shop_id, name, username, generate_password_hash(password),
                         phone, now_str()),
                    )
                    db.commit()
                    flash("Staff added.")
                    return redirect("/staff")
                except sqlite3.IntegrityError:
                    db.rollback()
                    error = "That username is already taken."

        staff_list = db.execute(
            "SELECT id, name, username, phone, created_at FROM users "
            "WHERE shop_id = ? AND role = 'staff' ORDER BY name",
            (shop_id,),
        ).fetchall()
        return render_template("staff.html", staff_list=staff_list, error=error,
                               form=request.form)
