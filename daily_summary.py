# daily_summary.py - End-of-day summary (owner only)
import re
from datetime import datetime, timedelta
from urllib.parse import quote

from flask import render_template, request, flash, session

from helpers import get_db, get_shop_id, login_required, role_required
from reports import parse_date               # same date checker as the reports
from customers import BALANCE_EXPR           # same credit balance rule as /dues
from insights import EXPIRY_DAYS             # same 7-day rule as the other pages

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def money(x):
    return "%.2f" % x


def whatsapp_number(phone):
    # Same rule as the planner: 10 digits get 91 in front. None if not usable.
    # (A small copy, so this file does not import planner.py and pandas.)
    if not phone:
        return None
    digits = re.sub(r"\D", "", phone)
    if phone.strip().startswith("+"):
        return digits if 10 <= len(digits) <= 15 else None
    if len(digits) == 10:
        return "91" + digits
    if len(digits) == 11 and digits.startswith("0"):
        return "91" + digits[1:]
    if len(digits) == 12 and digits.startswith("91"):
        return digits
    return None


def register(app):

    # ---------- /reports/daily ----------
    @app.route("/reports/daily")
    @login_required
    @role_required("owner")
    def reports_daily():
        db = get_db()
        shop_id = get_shop_id()
        today = datetime.now().date()
        today_text = today.strftime("%Y-%m-%d")

        # ---- which day? ?date=YYYY-MM-DD, default today, never in the future ----
        day = today_text
        raw = request.args.get("date", "").strip()
        if raw:
            clean = parse_date(raw)
            if clean is None:
                flash("Date must look like 2026-11-24. Showing today.", "error")
            elif clean > today_text:
                flash("The date cannot be in the future. Showing today.", "error")
            else:
                day = clean
        day_date = datetime.strptime(day, "%Y-%m-%d").date()
        is_today = (day == today_text)
        prev_day = (day_date - timedelta(days=1)).strftime("%Y-%m-%d")
        next_day = None if is_today else (day_date + timedelta(days=1)).strftime("%Y-%m-%d")

        shop = db.execute("SELECT name FROM shops WHERE id = ?", (shop_id,)).fetchone()

        # ---- 1. Sales of the day, by payment mode ----
        totals = db.execute(
            "SELECT COUNT(*) AS bills, ROUND(COALESCE(SUM(subtotal), 0), 2) AS subtotal, "
            "ROUND(COALESCE(SUM(discount), 0), 2) AS discount, "
            "ROUND(COALESCE(SUM(total), 0), 2) AS total "
            "FROM sales WHERE shop_id = ? AND substr(date_time, 1, 10) = ?",
            (shop_id, day),
        ).fetchone()
        by_mode = {m: {"bills": 0, "total": 0.0} for m in ("cash", "upi", "credit")}
        for r in db.execute(
            "SELECT payment_mode, COUNT(*) AS bills, ROUND(COALESCE(SUM(total), 0), 2) AS total "
            "FROM sales WHERE shop_id = ? AND substr(date_time, 1, 10) = ? GROUP BY payment_mode",
            (shop_id, day),
        ).fetchall():
            by_mode[r["payment_mode"]] = {"bills": r["bills"], "total": r["total"]}

        # ---- 2. Credit given and payments received on that day ----
        credit_given = payments_received = 0.0
        credit_entries = payment_entries = 0
        for r in db.execute(
            "SELECT type, COUNT(*) AS n, ROUND(COALESCE(SUM(amount), 0), 2) AS amount "
            "FROM credit_entries WHERE shop_id = ? AND date = ? GROUP BY type",
            (shop_id, day),
        ).fetchall():
            if r["type"] == "credit":
                credit_given, credit_entries = r["amount"], r["n"]
            else:
                payments_received, payment_entries = r["amount"], r["n"]

        # ---- 3. Cash expected in the drawer ----
        # Cash bills + credit payments. credit_entries does not store HOW a payment was made,
        # so payments are counted as cash. The page says so.
        drawer = {"cash_sales": by_mode["cash"]["total"],
                  "payments_received": payments_received,
                  "cash_expected": round(by_mode["cash"]["total"] + payments_received, 2),
                  "upi_sales": by_mode["upi"]["total"]}

        # ---- 4. Profit of the day (same formula as /reports/profit) ----
        pl = db.execute(
            "SELECT ROUND(COALESCE(SUM(si.line_total), 0), 2) AS revenue, "
            "ROUND(COALESCE(SUM(COALESCE(si.cost_at_sale, 0) * si.qty), 0), 2) AS cost, "
            "COALESCE(SUM(CASE WHEN si.cost_at_sale IS NULL OR si.cost_at_sale = 0 "
            "THEN 1 ELSE 0 END), 0) AS zero_cost_lines "
            "FROM sale_items si JOIN sales s ON s.id = si.sale_id "
            "WHERE s.shop_id = ? AND substr(s.date_time, 1, 10) = ?",
            (shop_id, day),
        ).fetchone()
        # discounts come from sales ALONE, so a bill's discount is not counted once per line
        profit = {"revenue": pl["revenue"], "cost": pl["cost"], "discounts": totals["discount"],
                  "profit": round(pl["revenue"] - pl["cost"] - totals["discount"], 2),
                  "zero_cost_lines": pl["zero_cost_lines"]}

        # ---- 5. Top 5 items of the day ----
        top_items = db.execute(
            "SELECT p.name, p.unit, ROUND(SUM(si.qty), 2) AS qty_sold, "
            "ROUND(SUM(si.line_total), 2) AS revenue "
            "FROM sale_items si JOIN sales s ON s.id = si.sale_id "
            "JOIN products p ON p.id = si.product_id "
            "WHERE s.shop_id = ? AND p.shop_id = ? AND substr(s.date_time, 1, 10) = ? "
            "GROUP BY p.id ORDER BY revenue DESC, p.name LIMIT 5",
            (shop_id, shop_id, day),
        ).fetchall()

        # ---- 6. Credit pending right now (not "as of that day") ----
        due_rows = db.execute(
            "SELECT c.id, " + BALANCE_EXPR + " AS balance "
            "FROM customers c JOIN credit_entries e ON e.customer_id = c.id AND e.shop_id = c.shop_id "
            "WHERE c.shop_id = ? GROUP BY c.id HAVING balance > 0",
            (shop_id,),
        ).fetchall()
        pending_credit = round(sum(r["balance"] for r in due_rows), 2)

        # ---- 7. Tomorrow's to-do list. Stock is only known for NOW, so only for today ----
        prep, prep_note = None, None
        if is_today:
            tomorrow = (today + timedelta(days=1)).strftime("%Y-%m-%d")
            soon = (today + timedelta(days=EXPIRY_DAYS)).strftime("%Y-%m-%d")
            low_where = "shop_id = ? AND reorder_level > 0 AND stock_qty <= reorder_level"
            exp_where = ("shop_id = ? AND stock_qty > 0 AND expiry_date IS NOT NULL "
                         "AND expiry_date != '' AND expiry_date <= ?")
            low_count = db.execute("SELECT COUNT(*) FROM products WHERE " + low_where,
                                   (shop_id,)).fetchone()[0]
            low_stock = db.execute(
                "SELECT name, unit, stock_qty, reorder_level FROM products WHERE " + low_where
                + " ORDER BY name LIMIT 15", (shop_id,)).fetchall()
            exp_count = db.execute("SELECT COUNT(*) FROM products WHERE " + exp_where,
                                   (shop_id, soon)).fetchone()[0]
            expiring = db.execute(
                "SELECT name, unit, stock_qty, expiry_date, "
                "CAST(julianday(expiry_date) - julianday(?) AS INTEGER) AS days_left "
                "FROM products WHERE " + exp_where + " ORDER BY expiry_date LIMIT 15",
                (today_text, shop_id, soon)).fetchall()
            pickups = db.execute(
                "SELECT o.id, o.pickup_slot, o.status, o.total, u.name AS customer_name "
                "FROM orders o JOIN users u ON u.id = o.customer_user_id "
                "WHERE o.shop_id = ? AND o.pickup_date = ? "
                "AND o.status IN ('placed', 'accepted', 'packed') "
                "ORDER BY o.pickup_slot, o.id LIMIT 10",
                (shop_id, tomorrow)).fetchall()
            open_orders = db.execute(
                "SELECT COUNT(*) FROM orders WHERE shop_id = ? "
                "AND status IN ('placed', 'accepted', 'packed')", (shop_id,)).fetchone()[0]
            prep = {"low_count": low_count, "low_stock": [dict(r) for r in low_stock],
                    "expiring_count": exp_count, "expiring": [dict(r) for r in expiring],
                    "pickups_tomorrow": [dict(r) for r in pickups], "open_orders": open_orders,
                    "tomorrow": tomorrow}
        else:
            prep_note = "Stock and pickups are shown for today only, because stock is not saved day by day."

        note = None
        if totals["bills"] == 0 and credit_entries == 0 and payment_entries == 0:
            note = "No bills or credit entries on this date."

        # ---- 8. WhatsApp message to the owner's own number ----
        lines = ["End-of-day summary - " + shop["name"] + " - " + day + " (" + WEEKDAYS[day_date.weekday()] + ")",
                 "Bills: " + str(totals["bills"]) + ", sales Rs." + money(totals["total"])
                 + " (cash " + money(by_mode["cash"]["total"]) + ", upi " + money(by_mode["upi"]["total"])
                 + ", credit " + money(by_mode["credit"]["total"]) + ")",
                 "Credit given Rs." + money(credit_given) + ", payments received Rs." + money(payments_received),
                 "Cash expected in drawer Rs." + money(drawer["cash_expected"]),
                 "Profit Rs." + money(profit["profit"]),
                 "Pending credit now Rs." + money(pending_credit) + " (" + str(len(due_rows)) + " customers)"]
        if prep:
            lines.append("Tomorrow: " + str(prep["low_count"]) + " low stock, "
                         + str(prep["expiring_count"]) + " expiring soon, "
                         + str(len(prep["pickups_tomorrow"])) + " pickups")
        message_text = "\n".join(lines)

        owner = db.execute("SELECT phone FROM users WHERE id = ?", (session["user_id"],)).fetchone()
        number = whatsapp_number(owner["phone"] if owner else None)
        whatsapp_url = "https://wa.me/" + (number or "") + "?text=" + quote(message_text, safe="")
        whatsapp_note = None if number else ("No usable phone number on your account, so WhatsApp "
                                             "will ask you to choose a chat.")

        return render_template(
            "reports_daily.html", shop=shop, day=day, weekday=WEEKDAYS[day_date.weekday()],
            is_today=is_today, prev_day=prev_day, next_day=next_day, note=note,
            summary=dict(totals), by_mode=by_mode,
            credit={"given": credit_given, "given_entries": credit_entries,
                    "payments": payments_received, "payment_entries": payment_entries},
            drawer=drawer, profit=profit, top_items=[dict(r) for r in top_items],
            pending_credit=pending_credit, dues_count=len(due_rows),
            prep=prep, prep_note=prep_note, expiry_days=EXPIRY_DAYS,
            message_text=message_text, whatsapp_url=whatsapp_url, whatsapp_note=whatsapp_note,
        )
