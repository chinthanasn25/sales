# reports.py - sales, top items, profit, sales CSV (owner only)
import csv
import io
from datetime import datetime, timedelta

from flask import render_template, request, redirect, flash, Response

from helpers import get_db, get_shop_id, login_required, role_required

# The "period" of a bill, written in SQL. Chosen from OUR dict only, never from the browser.
DAY_EXPR = "substr(s.date_time, 1, 10)"
PERIOD_EXPR = {
    "day": DAY_EXPR,
    "month": "substr(s.date_time, 1, 7)",
    # Monday of that week: go back (weekday number - 1) days. strftime %w: Sunday = 0.
    "week": ("date(" + DAY_EXPR + ", '-' || ((CAST(strftime('%w', " + DAY_EXPR
             + ") AS INTEGER) + 6) % 7) || ' days')"),
}


# ---------- small helper functions ----------

def parse_date(text):
    # "2026-11-24" -> "2026-11-24". Wrong text -> None. Also fixes "2026-1-5" to "2026-01-05".
    try:
        return datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return None


def read_range():
    # Reads ?from= and ?to=. Returns (date_from, date_to, error).
    today = datetime.now().date()
    text_from = request.args.get("from", "").strip()
    text_to = request.args.get("to", "").strip()

    d_to = parse_date(text_to) if text_to else today.strftime("%Y-%m-%d")
    d_from = None
    if d_to is not None:
        if text_from:
            d_from = parse_date(text_from)
        else:                                   # default: 30 days ending on d_to
            end = datetime.strptime(d_to, "%Y-%m-%d").date()
            d_from = (end - timedelta(days=29)).strftime("%Y-%m-%d")

    error = None
    if d_from is None or d_to is None:
        error = "Dates must look like 2026-11-24."
    elif d_from > d_to:                         # YYYY-MM-DD text compares correctly
        error = "The From date is after the To date."

    if error:                                   # fall back to the last 30 days
        d_to = today.strftime("%Y-%m-%d")
        d_from = (today - timedelta(days=29)).strftime("%Y-%m-%d")
    return d_from, d_to, error


def read_group(allowed, default):
    group = request.args.get("group", "").strip().lower()
    return group if group in allowed else default


def sales_rows(db, shop_id, d_from, d_to, group):
    # One row per day, week or month. Used by the page AND the CSV, so they always match.
    return db.execute(
        "SELECT " + PERIOD_EXPR[group] + " AS period, COUNT(*) AS bills, "
        "ROUND(COALESCE(SUM(s.subtotal), 0), 2) AS subtotal, "
        "ROUND(COALESCE(SUM(s.discount), 0), 2) AS discount, "
        "ROUND(COALESCE(SUM(s.total), 0), 2) AS total "
        "FROM sales s "
        "WHERE s.shop_id = ? AND substr(s.date_time, 1, 10) BETWEEN ? AND ? "
        "GROUP BY period ORDER BY period",
        (shop_id, d_from, d_to),
    ).fetchall()


def totals_of(rows):
    return {
        "bills": sum(r["bills"] for r in rows),
        "subtotal": round(sum(r["subtotal"] for r in rows), 2),
        "discount": round(sum(r["discount"] for r in rows), 2),
        "total": round(sum(r["total"] for r in rows), 2),
    }


def top_items(db, shop_id, d_from, d_to, order_by):
    # order_by comes from our own code below, never from the browser
    return db.execute(
        "SELECT p.id, p.name, p.unit, ROUND(SUM(si.qty), 2) AS qty_sold, "
        "ROUND(SUM(si.line_total), 2) AS revenue "
        "FROM sale_items si "
        "JOIN sales s ON s.id = si.sale_id "
        "JOIN products p ON p.id = si.product_id "
        "WHERE s.shop_id = ? AND p.shop_id = ? "
        "AND substr(s.date_time, 1, 10) BETWEEN ? AND ? "
        "GROUP BY p.id ORDER BY " + order_by + ", p.name LIMIT 10",
        (shop_id, shop_id, d_from, d_to),
    ).fetchall()


def register(app):

    # ---------- /reports/sales ----------
    @app.route("/reports/sales")
    @login_required
    @role_required("owner")
    def reports_sales():
        db = get_db()
        shop_id = get_shop_id()
        d_from, d_to, error = read_range()
        if error:
            flash(error, "error")
        group = read_group(("day", "week", "month"), "day")

        rows = sales_rows(db, shop_id, d_from, d_to, group)
        by_mode = db.execute(
            "SELECT s.payment_mode, COUNT(*) AS bills, "
            "ROUND(COALESCE(SUM(s.total), 0), 2) AS total "
            "FROM sales s "
            "WHERE s.shop_id = ? AND substr(s.date_time, 1, 10) BETWEEN ? AND ? "
            "GROUP BY s.payment_mode ORDER BY total DESC",
            (shop_id, d_from, d_to),
        ).fetchall()

        return render_template("reports_sales.html", rows=rows, totals=totals_of(rows),
                               by_mode=by_mode, group=group,
                               date_from=d_from, date_to=d_to)

    # ---------- /reports/top-items ----------
    @app.route("/reports/top-items")
    @login_required
    @role_required("owner")
    def reports_top_items():
        db = get_db()
        shop_id = get_shop_id()
        d_from, d_to, error = read_range()
        if error:
            flash(error, "error")

        top_by_qty = top_items(db, shop_id, d_from, d_to, "qty_sold DESC, revenue DESC")
        top_by_revenue = top_items(db, shop_id, d_from, d_to, "revenue DESC, qty_sold DESC")

        # Slow items: products in stock, fewest sold first (0 sold comes first).
        # The sales are filtered INSIDE the sub-query, so products with no sale stay in the list.
        slow_items = db.execute(
            "SELECT p.id, p.name, p.unit, p.stock_qty, "
            "ROUND(COALESCE(SUM(x.qty), 0), 2) AS qty_sold "
            "FROM products p LEFT JOIN ("
            "   SELECT si.product_id, si.qty FROM sale_items si "
            "   JOIN sales s ON s.id = si.sale_id "
            "   WHERE s.shop_id = ? AND substr(s.date_time, 1, 10) BETWEEN ? AND ?"
            ") x ON x.product_id = p.id "
            "WHERE p.shop_id = ? AND p.stock_qty > 0 "
            "GROUP BY p.id ORDER BY qty_sold ASC, p.name LIMIT 10",
            (shop_id, d_from, d_to, shop_id),
        ).fetchall()

        # How many in-stock products had no sale at all (the list above shows only 10)
        unsold_count = db.execute(
            "SELECT COUNT(*) FROM products p WHERE p.shop_id = ? AND p.stock_qty > 0 "
            "AND NOT EXISTS (SELECT 1 FROM sale_items si JOIN sales s ON s.id = si.sale_id "
            "WHERE si.product_id = p.id AND s.shop_id = ? "
            "AND substr(s.date_time, 1, 10) BETWEEN ? AND ?)",
            (shop_id, shop_id, d_from, d_to),
        ).fetchone()[0]

        return render_template("reports_top_items.html", top_by_qty=top_by_qty,
                               top_by_revenue=top_by_revenue, slow_items=slow_items,
                               unsold_count=unsold_count,
                               date_from=d_from, date_to=d_to)

    # ---------- /reports/profit ----------
    @app.route("/reports/profit")
    @login_required
    @role_required("owner")
    def reports_profit():
        db = get_db()
        shop_id = get_shop_id()
        d_from, d_to, error = read_range()
        if error:
            flash(error, "error")
        group = read_group(("day", "month"), "day")
        period = PERIOD_EXPR[group]

        # Query 1: revenue and cost from the bill lines (price_at_sale, cost_at_sale)
        item_rows = db.execute(
            "SELECT " + period + " AS period, "
            "ROUND(COALESCE(SUM(si.line_total), 0), 2) AS revenue, "
            "ROUND(COALESCE(SUM(COALESCE(si.cost_at_sale, 0) * si.qty), 0), 2) AS cost "
            "FROM sale_items si JOIN sales s ON s.id = si.sale_id "
            "WHERE s.shop_id = ? AND substr(s.date_time, 1, 10) BETWEEN ? AND ? "
            "GROUP BY period",
            (shop_id, d_from, d_to),
        ).fetchall()

        # Query 2: discounts, read from sales ALONE. A discount belongs to the whole bill,
        # so joining sale_items here would count it once per line.
        discount_rows = db.execute(
            "SELECT " + period + " AS period, "
            "ROUND(COALESCE(SUM(s.discount), 0), 2) AS discounts "
            "FROM sales s "
            "WHERE s.shop_id = ? AND substr(s.date_time, 1, 10) BETWEEN ? AND ? "
            "GROUP BY period",
            (shop_id, d_from, d_to),
        ).fetchall()

        items = {r["period"]: r for r in item_rows}
        discounts = {r["period"]: r["discounts"] for r in discount_rows}

        rows = []
        for p in sorted(set(items) | set(discounts)):
            revenue = items[p]["revenue"] if p in items else 0
            cost = items[p]["cost"] if p in items else 0
            disc = discounts.get(p, 0)
            rows.append({"period": p, "revenue": revenue, "cost": cost,
                         "discounts": disc, "profit": round(revenue - cost - disc, 2)})

        revenue = round(sum(r["revenue"] for r in rows), 2)
        cost = round(sum(r["cost"] for r in rows), 2)
        disc = round(sum(r["discounts"] for r in rows), 2)
        profit = round(revenue - cost - disc, 2)
        net_sales = round(revenue - disc, 2)

        # Lines with no cost saved make profit look bigger than it is: warn about them
        zero_cost_lines = db.execute(
            "SELECT COUNT(*) FROM sale_items si JOIN sales s ON s.id = si.sale_id "
            "WHERE s.shop_id = ? AND substr(s.date_time, 1, 10) BETWEEN ? AND ? "
            "AND (si.cost_at_sale IS NULL OR si.cost_at_sale = 0)",
            (shop_id, d_from, d_to),
        ).fetchone()[0]

        summary = {
            "revenue": revenue, "cost": cost, "discounts": disc, "profit": profit,
            "net_sales": net_sales,
            "margin_percent": round(profit / net_sales * 100, 1) if net_sales > 0 else None,
            "zero_cost_lines": zero_cost_lines,
        }
        return render_template("reports_profit.html", summary=summary, rows=rows,
                               group=group, date_from=d_from, date_to=d_to)

    # ---------- /reports/sales.csv ----------
    @app.route("/reports/sales.csv")
    @login_required
    @role_required("owner")
    def reports_sales_csv():
        db = get_db()
        shop_id = get_shop_id()
        d_from, d_to, error = read_range()
        if error:
            flash(error, "error")
            return redirect("/reports/sales")
        group = read_group(("day", "week", "month"), "day")

        rows = sales_rows(db, shop_id, d_from, d_to, group)
        totals = totals_of(rows)

        out = io.StringIO()
        writer = csv.writer(out)
        label = {"day": "Date", "week": "Week starting (Monday)", "month": "Month"}[group]
        writer.writerow([label, "Bills", "Subtotal", "Discount", "Total"])
        for r in rows:
            writer.writerow([r["period"], r["bills"], r["subtotal"], r["discount"], r["total"]])
        writer.writerow(["TOTAL", totals["bills"], totals["subtotal"],
                         totals["discount"], totals["total"]])

        filename = "sales_report_" + d_from + "_to_" + d_to + ".csv"
        return Response(
            "\ufeff" + out.getvalue(),            # BOM so Excel reads the file correctly
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=" + filename},
        )
