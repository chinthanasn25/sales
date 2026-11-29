# products.py - products, categories, suppliers, stock, alerts, stock report
import csv
import io
import math
import re
import sqlite3
from datetime import datetime, timedelta

from flask import render_template, request, redirect, flash, Response, session

from helpers import get_db, get_shop_id, login_required, role_required, now_str, today_str

UNITS = ("kg", "pcs", "litre")                      # same as the schema CHECK
PHONE_PATTERN = re.compile(r"^[0-9+\- ]{6,15}$")    # digits, +, - and spaces


# ---------- small helper functions ----------

def to_number(text, label, required=False):
    # Form text -> number that is not negative. Returns (value, error).
    text = (text or "").strip()
    if text == "":
        if required:
            return None, label + " is required."
        return None, None
    try:
        value = float(text)
    except ValueError:
        return None, label + " must be a number."
    if not math.isfinite(value):                    # blocks "nan" and "inf"
        return None, label + " must be a number."
    if value < 0:
        return None, label + " cannot be negative."
    return round(value, 2), None                    # money and qty: 2 decimals


def to_int(text):
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def valid_date(text):
    try:
        datetime.strptime(text, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def owned(db, table, row_id, shop_id):
    # Returns the row only if it belongs to THIS shop, else None.
    if table not in ("categories", "suppliers", "products"):
        raise ValueError("bad table")               # table name is from our code only
    return db.execute(
        "SELECT * FROM " + table + " WHERE id = ? AND shop_id = ?", (row_id, shop_id)
    ).fetchone()


def optional_owned_id(db, table, text, shop_id, label):
    # Blank is fine (None). A filled id must belong to this shop.
    text = (text or "").strip()
    if text == "":
        return None, None
    row_id = to_int(text)
    if row_id is None or owned(db, table, row_id, shop_id) is None:
        return None, "Choose a valid " + label + "."
    return row_id, None


def check_qty_for_unit(unit, qty, label):
    if unit == "pcs" and qty != int(qty):
        return label + " must be a whole number for pcs items."
    return None


def read_product_form(db, shop_id):
    # Reads and checks the add/edit form. Returns (values, error).
    f = request.form
    name = f.get("name", "").strip()
    unit = f.get("unit", "").strip()
    expiry_date = f.get("expiry_date", "").strip() or None
    show_online = 1 if f.get("show_online") == "1" else 0

    cost_price, e1 = to_number(f.get("cost_price"), "Cost price", required=True)
    selling_price, e2 = to_number(f.get("selling_price"), "Selling price", required=True)
    mrp, e3 = to_number(f.get("mrp"), "MRP")
    reorder_level, e4 = to_number(f.get("reorder_level"), "Reorder level")
    category_id, e5 = optional_owned_id(db, "categories", f.get("category_id"), shop_id, "category")
    supplier_id, e6 = optional_owned_id(db, "suppliers", f.get("supplier_id"), shop_id, "supplier")

    if not name:
        error = "Product name is required."
    elif unit not in UNITS:
        error = "Choose kg, pcs or litre."
    else:
        error = e1 or e2 or e3 or e4 or e5 or e6
    if not error and expiry_date:
        try:                                        # also pads 2026-1-5 to 2026-01-05
            expiry_date = datetime.strptime(expiry_date, "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            error = "Expiry date must look like 2026-12-31."
    if error:
        return None, error

    return {
        "name": name, "category_id": category_id, "supplier_id": supplier_id,
        "unit": unit, "cost_price": cost_price, "selling_price": selling_price,
        "mrp": mrp, "reorder_level": reorder_level if reorder_level is not None else 0,
        "expiry_date": expiry_date, "show_online": show_online,
    }, None


def register(app):

    # ---------- /products ----------
    @app.route("/products")
    @login_required
    @role_required("owner", "staff")
    def products():
        db = get_db()
        shop_id = get_shop_id()
        q = request.args.get("q", "").strip()
        category = request.args.get("category", "").strip()

        sql = (
            "SELECT p.*, c.name AS category_name, s.name AS supplier_name "
            "FROM products p "
            "LEFT JOIN categories c ON c.id = p.category_id "
            "LEFT JOIN suppliers s ON s.id = p.supplier_id "
            "WHERE p.shop_id = ?"
        )
        params = [shop_id]
        if q:
            sql += " AND p.name LIKE ?"
            params.append("%" + q + "%")
        if category.isdigit():
            sql += " AND p.category_id = ?"
            params.append(int(category))
        sql += " ORDER BY p.name"

        category_list = db.execute(
            "SELECT id, name FROM categories WHERE shop_id = ? ORDER BY name", (shop_id,)
        ).fetchall()
        supplier_list = db.execute(
            "SELECT id, name FROM suppliers WHERE shop_id = ? ORDER BY name", (shop_id,)
        ).fetchall()

        return render_template(
            "products.html",
            products=db.execute(sql, params).fetchall(),
            categories=category_list,
            suppliers=supplier_list,
            units=UNITS,
            q=q,
            category=category,
        )

    # ---------- /products/add ----------
    @app.route("/products/add", methods=["POST"])
    @login_required
    @role_required("owner", "staff")
    def product_add():
        db = get_db()
        shop_id = get_shop_id()
        v, error = read_product_form(db, shop_id)
        if error:
            flash(error, "error")
            return redirect("/products")

        db.execute(
            "INSERT INTO products (shop_id, name, category_id, supplier_id, unit, cost_price, "
            "selling_price, mrp, stock_qty, reorder_level, expiry_date, show_online, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)",      # stock_qty starts at 0
            (shop_id, v["name"], v["category_id"], v["supplier_id"], v["unit"],
             v["cost_price"], v["selling_price"], v["mrp"], v["reorder_level"],
             v["expiry_date"], v["show_online"], now_str()),
        )
        db.commit()
        flash("Product added. Add its first stock with Stock in.", "success")
        return redirect("/products")

    # ---------- /products/<id>/edit ----------
    @app.route("/products/<int:product_id>/edit", methods=["POST"])
    @login_required
    @role_required("owner", "staff")
    def product_edit(product_id):
        db = get_db()
        shop_id = get_shop_id()
        if owned(db, "products", product_id, shop_id) is None:
            flash("Product not found.", "error")
            return redirect("/products")

        v, error = read_product_form(db, shop_id)
        if error:
            flash(error, "error")
            return redirect("/products")

        # stock_qty is NOT in this UPDATE. Stock changes only in the stock routes.
        db.execute(
            "UPDATE products SET name = ?, category_id = ?, supplier_id = ?, unit = ?, "
            "cost_price = ?, selling_price = ?, mrp = ?, reorder_level = ?, "
            "expiry_date = ?, show_online = ? WHERE id = ? AND shop_id = ?",
            (v["name"], v["category_id"], v["supplier_id"], v["unit"], v["cost_price"],
             v["selling_price"], v["mrp"], v["reorder_level"], v["expiry_date"],
             v["show_online"], product_id, shop_id),
        )
        db.commit()
        flash("Product updated.", "success")
        return redirect("/products")

    # ---------- /products/<id>/delete ----------
    @app.route("/products/<int:product_id>/delete", methods=["POST"])
    @login_required
    @role_required("owner", "staff")
    def product_delete(product_id):
        db = get_db()
        shop_id = get_shop_id()
        product = owned(db, "products", product_id, shop_id)
        if product is None:
            flash("Product not found.", "error")
            return redirect("/products")

        bill_lines = db.execute(
            "SELECT COUNT(*) FROM sale_items WHERE product_id = ?", (product_id,)
        ).fetchone()[0]
        stock_rows = db.execute(
            "SELECT COUNT(*) FROM stock_entries WHERE product_id = ? AND shop_id = ?",
            (product_id, shop_id),
        ).fetchone()[0]
        order_lines = db.execute(
            "SELECT COUNT(*) FROM order_items WHERE product_id = ?", (product_id,)
        ).fetchone()[0]

        used = []
        if bill_lines:
            used.append(str(bill_lines) + " bill line(s)")
        if stock_rows:
            used.append(str(stock_rows) + " stock entry(ies)")
        if order_lines:
            used.append(str(order_lines) + " order line(s)")
        if used:
            flash("Cannot delete '" + product["name"] + "' because it is used in "
                  + ", ".join(used) + ". Old bills and stock history must stay correct. "
                  "Set its stock to 0 and turn off show online instead.", "error")
            return redirect("/products")

        try:
            db.execute("DELETE FROM products WHERE id = ? AND shop_id = ?", (product_id, shop_id))
            db.commit()
        except sqlite3.IntegrityError:      # safety net: something else still uses it
            db.rollback()
            flash("Cannot delete '" + product["name"] + "' because other records use it.", "error")
            return redirect("/products")

        flash("Product deleted.", "success")
        return redirect("/products")

    # ---------- /categories ----------
    @app.route("/categories", methods=["GET", "POST"])
    @login_required
    @role_required("owner", "staff")
    def categories():
        db = get_db()
        shop_id = get_shop_id()

        if request.method == "POST":
            name = request.form.get("name", "").strip()
            if not name:
                flash("Category name is required.", "error")
            elif db.execute(
                "SELECT id FROM categories WHERE shop_id = ? AND lower(name) = lower(?)",
                (shop_id, name),
            ).fetchone():
                flash("That category already exists.", "error")
            else:
                db.execute("INSERT INTO categories (shop_id, name) VALUES (?, ?)", (shop_id, name))
                db.commit()
                flash("Category added.", "success")
            return redirect("/categories")

        rows = db.execute(
            "SELECT c.id, c.name, COUNT(p.id) AS product_count "
            "FROM categories c LEFT JOIN products p "
            "ON p.category_id = c.id AND p.shop_id = c.shop_id "
            "WHERE c.shop_id = ? GROUP BY c.id ORDER BY c.name",
            (shop_id,),
        ).fetchall()
        return render_template("categories.html", categories=rows)

    # ---------- /suppliers ----------
    @app.route("/suppliers", methods=["GET", "POST"])
    @login_required
    @role_required("owner", "staff")
    def suppliers():
        db = get_db()
        shop_id = get_shop_id()

        if request.method == "POST":
            name = request.form.get("name", "").strip()
            phone = request.form.get("phone", "").strip() or None
            address = request.form.get("address", "").strip() or None
            if not name:
                flash("Supplier name is required.", "error")
            elif phone and not PHONE_PATTERN.match(phone):
                flash("Phone can have only digits, +, - and spaces (6 to 15 characters).", "error")
            elif db.execute(
                "SELECT id FROM suppliers WHERE shop_id = ? AND lower(name) = lower(?)",
                (shop_id, name),
            ).fetchone():
                flash("That supplier already exists.", "error")
            else:
                db.execute(
                    "INSERT INTO suppliers (shop_id, name, phone, address) VALUES (?, ?, ?, ?)",
                    (shop_id, name, phone, address),
                )
                db.commit()
                flash("Supplier added.", "success")
            return redirect("/suppliers")

        rows = db.execute(
            "SELECT s.id, s.name, s.phone, s.address, COUNT(p.id) AS product_count "
            "FROM suppliers s LEFT JOIN products p "
            "ON p.supplier_id = s.id AND p.shop_id = s.shop_id "
            "WHERE s.shop_id = ? GROUP BY s.id ORDER BY s.name",
            (shop_id,),
        ).fetchall()
        return render_template("suppliers.html", suppliers=rows)

    # ---------- /stock/in ----------
    @app.route("/stock/in", methods=["POST"])
    @login_required
    @role_required("owner", "staff")
    def stock_in():
        db = get_db()
        shop_id = get_shop_id()
        product_id = to_int(request.form.get("product_id"))
        product = owned(db, "products", product_id, shop_id)
        qty, e1 = to_number(request.form.get("qty"), "Quantity", required=True)
        unit_cost, e2 = to_number(request.form.get("unit_cost"), "Unit cost")
        note = request.form.get("note", "").strip() or None

        if product is None:
            error = "Product not found."
        elif e1 or e2:
            error = e1 or e2
        elif qty <= 0:
            error = "Quantity must be more than 0."
        else:
            error = check_qty_for_unit(product["unit"], qty, "Quantity")
        if error:
            flash(error, "error")
            return redirect("/products")

        try:
            # two writes, one transaction: both saved or neither
            db.execute(
                "INSERT INTO stock_entries (shop_id, product_id, qty, type, unit_cost, note, date, user_id) "
                "VALUES (?, ?, ?, 'in', ?, ?, ?, ?)",
                (shop_id, product_id, qty, unit_cost, note, today_str(), session["user_id"]),
            )
            db.execute(
                "UPDATE products SET stock_qty = stock_qty + ? WHERE id = ? AND shop_id = ?",
                (qty, product_id, shop_id),
            )
            db.commit()
        except sqlite3.Error:
            db.rollback()
            flash("Could not save the stock. Nothing was changed.", "error")
            return redirect("/products")

        new_total = round((product["stock_qty"] or 0) + qty, 2)
        flash("Added " + str(qty) + " " + product["unit"] + " to " + product["name"]
              + ". Stock now " + str(new_total) + ".", "success")
        return redirect("/products")

    # ---------- /stock/adjust ----------
    @app.route("/stock/adjust", methods=["POST"])
    @login_required
    @role_required("owner", "staff")
    def stock_adjust():
        db = get_db()
        shop_id = get_shop_id()
        product_id = to_int(request.form.get("product_id"))
        product = owned(db, "products", product_id, shop_id)
        new_qty, e1 = to_number(request.form.get("new_qty"), "New quantity", required=True)
        note = request.form.get("note", "").strip() or None

        if product is None:
            error = "Product not found."
        elif e1:
            error = e1
        else:
            error = check_qty_for_unit(product["unit"], new_qty, "New quantity")
        if error:
            flash(error, "error")
            return redirect("/products")

        current = product["stock_qty"] or 0
        difference = round(new_qty - current, 2)        # can be negative
        if difference == 0:
            flash("Stock is already " + str(new_qty) + ". Nothing changed.", "info")
            return redirect("/products")

        try:
            db.execute(
                "INSERT INTO stock_entries (shop_id, product_id, qty, type, unit_cost, note, date, user_id) "
                "VALUES (?, ?, ?, 'adjust', NULL, ?, ?, ?)",
                (shop_id, product_id, difference, note, today_str(), session["user_id"]),
            )
            db.execute(
                "UPDATE products SET stock_qty = ? WHERE id = ? AND shop_id = ?",
                (new_qty, product_id, shop_id),
            )
            db.commit()
        except sqlite3.Error:
            db.rollback()
            flash("Could not save the correction. Nothing was changed.", "error")
            return redirect("/products")

        flash(product["name"] + ": stock changed from " + str(current) + " to "
              + str(new_qty) + " (" + ("+" if difference > 0 else "") + str(difference) + ").",
              "success")
        return redirect("/products")

    # ---------- /alerts ----------
    @app.route("/alerts")
    @login_required
    @role_required("owner", "staff")
    def alerts():
        db = get_db()
        shop_id = get_shop_id()
        today = today_str()
        soon = (datetime.now() + timedelta(days=7)).strftime("%Y-%m-%d")

        base = (
            "SELECT p.id, p.name, p.unit, p.stock_qty, p.reorder_level, p.expiry_date, "
            "s.name AS supplier_name, "
            "CAST(julianday(p.expiry_date) - julianday(?) AS INTEGER) AS days_left "
            "FROM products p LEFT JOIN suppliers s ON s.id = p.supplier_id "
            "WHERE p.shop_id = ? "
        )
        has_expiry = "AND p.expiry_date IS NOT NULL AND p.expiry_date != '' "

        low_stock = db.execute(
            base + "AND p.reorder_level > 0 AND p.stock_qty <= p.reorder_level ORDER BY p.name",
            (today, shop_id),
        ).fetchall()
        expired = db.execute(
            base + has_expiry + "AND p.expiry_date < ? ORDER BY p.expiry_date",
            (today, shop_id, today),
        ).fetchall()
        expiring_soon = db.execute(
            base + has_expiry + "AND p.expiry_date >= ? AND p.expiry_date <= ? ORDER BY p.expiry_date",
            (today, shop_id, today, soon),
        ).fetchall()

        return render_template("alerts.html", low_stock=low_stock, expired=expired,
                               expiring_soon=expiring_soon, today=today)

    # ---------- /stock/report.csv ----------
    @app.route("/stock/report.csv")
    @login_required
    @role_required("owner", "staff")
    def stock_report_csv():
        db = get_db()
        shop_id = get_shop_id()
        rows = db.execute(
            "SELECT p.name, c.name AS category, s.name AS supplier, p.unit, p.stock_qty, "
            "p.reorder_level, p.cost_price, p.selling_price, p.mrp, p.expiry_date "
            "FROM products p "
            "LEFT JOIN categories c ON c.id = p.category_id "
            "LEFT JOIN suppliers s ON s.id = p.supplier_id "
            "WHERE p.shop_id = ? ORDER BY p.name",
            (shop_id,),
        ).fetchall()

        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["Product", "Category", "Supplier", "Unit", "Stock", "Reorder level",
                         "Cost price", "Selling price", "MRP", "Expiry date", "Stock value (cost)"])
        for r in rows:
            stock_value = round((r["stock_qty"] or 0) * (r["cost_price"] or 0), 2)
            writer.writerow([r["name"], r["category"] or "", r["supplier"] or "", r["unit"],
                             r["stock_qty"], r["reorder_level"], r["cost_price"],
                             r["selling_price"], r["mrp"] or "", r["expiry_date"] or "",
                             stock_value])

        filename = "stock_report_" + today_str() + ".csv"
        return Response(
            "\ufeff" + out.getvalue(),          # BOM so Excel shows Kannada names correctly
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=" + filename},
        )
