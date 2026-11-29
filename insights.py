# insights.py - Money Leak dashboard, Margin Guard, Smart Markdown (owner only)
import math
from datetime import datetime, timedelta

from flask import render_template

from helpers import get_db, get_shop_id, login_required, role_required
from customers import BALANCE_EXPR          # same credit balance rule as /dues

# ---- rules in ONE place: change a number here and all pages follow ----
LOOKBACK_DAYS = 30       # "last 30 days" of sales
STUCK_DAYS = 30          # no sale for this long = stuck stock
EXPIRY_DAYS = 7          # near-expiry window
MIN_HISTORY_DAYS = 7     # least sales history we trust for Smart Markdown
MIN_DISCOUNT = 10        # percent
MAX_DISCOUNT = 30        # percent


# ---------- small helper functions ----------

def to_date(text):
    # "2026-11-24" or "2026-11-24 10:30" -> a date. Bad or empty text -> None.
    try:
        return datetime.strptime((text or "")[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def fmt(x):
    return "%g" % round(x, 2)                # 2.50 -> "2.5", 3.0 -> "3"


def history_days(db, shop_id, today):
    # How many days of sales this shop has (first sale to today). None = no sales at all.
    row = db.execute(
        "SELECT MIN(substr(date_time, 1, 10)) FROM sales WHERE shop_id = ?", (shop_id,)
    ).fetchone()
    first = to_date(row[0])
    if first is None:
        return None
    return max((today - first).days + 1, 1)


def units_sold(db, shop_id, start_text, product_id=None):
    # {product_id: units sold from start_text until now}
    sql = ("SELECT si.product_id, ROUND(SUM(si.qty), 2) AS units "
           "FROM sale_items si JOIN sales s ON s.id = si.sale_id "
           "WHERE s.shop_id = ? AND substr(s.date_time, 1, 10) >= ?")
    params = [shop_id, start_text]
    if product_id is not None:
        sql += " AND si.product_id = ?"
        params.append(product_id)
    sql += " GROUP BY si.product_id"
    return {r["product_id"]: r["units"] for r in db.execute(sql, params).fetchall()}


# ---------- Smart Markdown logic (no session used, so other modules can import it) ----------

def compute_markdown(product, units_30d, history, today):
    # Pure calculation. Always returns a dict. suggested_price is None when there is no suggestion.
    out = {"days_left": None, "avg_daily_sales": None, "expected_sold": None,
           "extra_stock": None, "discount_percent": None, "suggested_price": None,
           "capped_at_cost": False, "reason": ""}
    expiry = to_date(product["expiry_date"])
    if expiry is None:
        out["reason"] = "No expiry date saved."
        return out

    days_left = (expiry - today).days
    out["days_left"] = days_left
    stock = product["stock_qty"] or 0
    cost = product["cost_price"] or 0
    price = product["selling_price"] or 0
    unit = product["unit"] or ""

    if days_left < 0:
        out["reason"] = "Already expired. It cannot be sold, so no markdown."
        return out
    if days_left > EXPIRY_DAYS:
        out["reason"] = "Expires in more than " + str(EXPIRY_DAYS) + " days."
        return out
    if stock <= 0:
        out["reason"] = "No stock."
        return out
    if cost <= 0:
        out["reason"] = "No cost price saved, so a safe price cannot be worked out."
        return out
    if price <= cost:
        out["reason"] = "Selling price is already at or below cost. No room for a discount."
        return out
    if history is None or history < MIN_HISTORY_DAYS:
        out["reason"] = ("Not enough data: the shop needs at least " + str(MIN_HISTORY_DAYS)
                         + " days of sales history to estimate daily sales.")
        return out

    window = min(LOOKBACK_DAYS, history)              # days we really have
    avg_daily = (units_30d or 0) / window
    selling_days = days_left + 1                      # today up to and including the expiry day
    expected = avg_daily * selling_days
    extra = stock - expected
    out["avg_daily_sales"] = round(avg_daily, 2)
    out["expected_sold"] = round(expected, 2)
    out["extra_stock"] = round(max(extra, 0), 2)

    if days_left == 0:
        when = "today (the last day)"
    elif days_left == 1:
        when = "in 1 day"
    else:
        when = "in " + str(days_left) + " days"
    facts = ("Expires " + when + " (" + product["expiry_date"] + "). Stock " + fmt(stock) + " "
             + unit + ". Sold " + fmt(units_30d or 0) + " " + unit + " in the last " + str(window)
             + " days, about " + fmt(avg_daily) + " a day, so about " + fmt(expected) + " "
             + unit + " should sell before expiry.")

    if extra <= 0:
        out["reason"] = facts + " Stock should sell in time, so no markdown."
        return out

    ratio = min(extra / stock, 1)                     # share of stock that is extra, 0 to 1
    pct = MIN_DISCOUNT + (MAX_DISCOUNT - MIN_DISCOUNT) * ratio
    pct = int(5 * round(pct / 5))                     # steps of 5: 10, 15, 20, 25, 30
    pct = max(MIN_DISCOUNT, min(MAX_DISCOUNT, pct))

    new_price = round(price * (1 - pct / 100), 2)
    capped = False
    if new_price < cost:                              # never go below cost price
        new_price = round(cost, 2)
        capped = True
    if new_price >= price:
        out["reason"] = facts + " No room to discount without going below cost."
        return out

    out["discount_percent"] = round((1 - new_price / price) * 100, 1)
    out["suggested_price"] = new_price
    out["capped_at_cost"] = capped
    out["reason"] = (facts + " Extra stock is about " + fmt(extra) + " " + unit + " ("
                     + str(round(ratio * 100)) + "% of stock). Suggested " + str(pct) + "% off"
                     + (", but kept at cost price so there is no loss." if capped else "."))
    return out


def markdown_rows(db, shop_id):
    # Near-expiry products with stock, each with its markdown result.
    today = datetime.now().date()
    today_text = today.strftime("%Y-%m-%d")
    soon_text = (today + timedelta(days=EXPIRY_DAYS)).strftime("%Y-%m-%d")
    start = (today - timedelta(days=LOOKBACK_DAYS - 1)).strftime("%Y-%m-%d")

    products = db.execute(
        "SELECT id, name, unit, stock_qty, cost_price, selling_price, mrp, expiry_date "
        "FROM products WHERE shop_id = ? AND stock_qty > 0 "
        "AND expiry_date IS NOT NULL AND expiry_date != '' "
        "AND expiry_date >= ? AND expiry_date <= ? ORDER BY expiry_date, name",
        (shop_id, today_text, soon_text),
    ).fetchall()
    history = history_days(db, shop_id, today)
    sold = units_sold(db, shop_id, start)

    suggestions, skipped = [], []
    for p in products:
        result = compute_markdown(p, sold.get(p["id"], 0), history, today)
        row = dict(p)
        row.update(result)
        if result["suggested_price"] is not None:
            suggestions.append(row)
        else:
            skipped.append(row)
    return suggestions, skipped, history


def markdown_price(db, shop_id, product_id):
    # For other modules (storefront). Suggested price of ONE product, or None.
    today = datetime.now().date()
    product = db.execute(
        "SELECT id, name, unit, stock_qty, cost_price, selling_price, mrp, expiry_date "
        "FROM products WHERE id = ? AND shop_id = ?",
        (product_id, shop_id),
    ).fetchone()
    if product is None:
        return None
    start = (today - timedelta(days=LOOKBACK_DAYS - 1)).strftime("%Y-%m-%d")
    units = units_sold(db, shop_id, start, product_id).get(product_id, 0)
    result = compute_markdown(product, units, history_days(db, shop_id, today), today)
    return result["suggested_price"]


def markdown_prices(db, shop_id):
    # For other modules: {product_id: price} for every product that has a suggestion.
    suggestions, _skipped, _history = markdown_rows(db, shop_id)
    return {r["id"]: r["suggested_price"] for r in suggestions}


def register(app):

    # ---------- /insights/money-leaks ----------
    @app.route("/insights/money-leaks")
    @login_required
    @role_required("owner")
    def insights_money_leaks():
        db = get_db()
        shop_id = get_shop_id()
        today = datetime.now().date()
        today_text = today.strftime("%Y-%m-%d")
        soon_text = (today + timedelta(days=EXPIRY_DAYS)).strftime("%Y-%m-%d")
        start_text = (today - timedelta(days=LOOKBACK_DAYS - 1)).strftime("%Y-%m-%d")

        has_products = db.execute(
            "SELECT COUNT(*) FROM products WHERE shop_id = ?", (shop_id,)
        ).fetchone()[0] > 0

        # ---- 1. Stock not sold for 30+ days ----
        stock_rows = db.execute(
            "SELECT p.id, p.name, p.unit, p.stock_qty, p.cost_price, p.created_at, ls.last_sale "
            "FROM products p LEFT JOIN ("
            "   SELECT si.product_id, MAX(substr(s.date_time, 1, 10)) AS last_sale "
            "   FROM sale_items si JOIN sales s ON s.id = si.sale_id "
            "   WHERE s.shop_id = ? GROUP BY si.product_id"
            ") ls ON ls.product_id = p.id "
            "WHERE p.shop_id = ? AND p.stock_qty > 0",
            (shop_id, shop_id),
        ).fetchall()

        unsold_items, unknown_age_count = [], 0
        for r in stock_rows:
            # idle since the last sale; if never sold, since the day it was added
            ref = to_date(r["last_sale"] or r["created_at"])
            if ref is None:
                unknown_age_count += 1
                continue
            idle = (today - ref).days
            if idle < STUCK_DAYS:
                continue
            unsold_items.append({
                "id": r["id"], "name": r["name"], "unit": r["unit"],
                "stock_qty": r["stock_qty"], "cost_price": r["cost_price"],
                "stock_value": round(r["stock_qty"] * (r["cost_price"] or 0), 2),
                "last_sale": r["last_sale"], "never_sold": r["last_sale"] is None,
                "days_idle": idle, "no_cost_price": not r["cost_price"],
            })
        unsold_items.sort(key=lambda x: x["stock_value"], reverse=True)

        hist = history_days(db, shop_id, today)
        unsold_note = None
        if hist is None:
            unsold_note = ("Not enough data: no sales recorded yet, so items are counted "
                           "from the day they were added.")
        elif hist < STUCK_DAYS:
            unsold_note = ("Not enough data: sales history is only " + str(hist)
                           + " days. This list may be incomplete.")

        # ---- 2. Expired and near-expiry stock ----
        expiry_rows = db.execute(
            "SELECT id, name, unit, stock_qty, cost_price, expiry_date FROM products "
            "WHERE shop_id = ? AND stock_qty > 0 AND expiry_date IS NOT NULL "
            "AND expiry_date != '' AND expiry_date <= ? ORDER BY expiry_date, name",
            (shop_id, soon_text),
        ).fetchall()
        expired_items, near_expiry_items = [], []
        for r in expiry_rows:
            expiry = to_date(r["expiry_date"])
            if expiry is None:
                continue
            item = dict(r)
            item["days_left"] = (expiry - today).days
            item["stock_value"] = round(r["stock_qty"] * (r["cost_price"] or 0), 2)
            item["no_cost_price"] = not r["cost_price"]
            if r["expiry_date"] < today_text:
                expired_items.append(item)
            else:
                near_expiry_items.append(item)
        expiry_tracked = db.execute(
            "SELECT COUNT(*) FROM products WHERE shop_id = ? "
            "AND expiry_date IS NOT NULL AND expiry_date != ''",
            (shop_id,),
        ).fetchone()[0]
        expiry_note = None
        if expiry_tracked == 0:
            expiry_note = "Not enough data: no product has an expiry date saved."

        # ---- 3. Pending credit and top 5 dues ----
        due_rows = db.execute(
            "SELECT c.id, c.name, c.phone, " + BALANCE_EXPR + " AS balance "
            "FROM customers c JOIN credit_entries e "
            "ON e.customer_id = c.id AND e.shop_id = c.shop_id "
            "WHERE c.shop_id = ? GROUP BY c.id HAVING balance > 0 ORDER BY balance DESC",
            (shop_id,),
        ).fetchall()
        pending_credit = round(sum(r["balance"] for r in due_rows), 2)
        top_dues = [dict(r) for r in due_rows[:5]]
        credit_entry_count = db.execute(
            "SELECT COUNT(*) FROM credit_entries WHERE shop_id = ?", (shop_id,)
        ).fetchone()[0]
        credit_note = None
        if credit_entry_count == 0:
            credit_note = "Not enough data: no credit entries yet."

        # ---- 4. Items sold below cost price (last 30 days) ----
        below_cost_items = db.execute(
            "SELECT p.id, p.name, p.unit, COUNT(*) AS bill_lines, "
            "ROUND(SUM(si.qty), 2) AS qty_sold, "
            "ROUND(SUM(si.line_total) / SUM(si.qty), 2) AS avg_price, "
            "ROUND(SUM(si.cost_at_sale * si.qty) / SUM(si.qty), 2) AS avg_cost, "
            "ROUND(SUM((si.cost_at_sale - si.price_at_sale) * si.qty), 2) AS loss "
            "FROM sale_items si "
            "JOIN sales s ON s.id = si.sale_id "
            "JOIN products p ON p.id = si.product_id "
            "WHERE s.shop_id = ? AND p.shop_id = ? "
            "AND substr(s.date_time, 1, 10) >= ? "
            "AND si.cost_at_sale IS NOT NULL AND si.cost_at_sale > 0 "
            "AND si.price_at_sale < si.cost_at_sale "
            "GROUP BY p.id ORDER BY loss DESC",
            (shop_id, shop_id, start_text),
        ).fetchall()
        below_cost_loss = round(sum(r["loss"] for r in below_cost_items), 2)
        below_cost_unchecked = db.execute(
            "SELECT COUNT(*) FROM sale_items si JOIN sales s ON s.id = si.sale_id "
            "WHERE s.shop_id = ? AND substr(s.date_time, 1, 10) >= ? "
            "AND (si.cost_at_sale IS NULL OR si.cost_at_sale = 0)",
            (shop_id, start_text),
        ).fetchone()[0]
        sales_in_range = db.execute(
            "SELECT COUNT(*) FROM sales WHERE shop_id = ? AND substr(date_time, 1, 10) >= ?",
            (shop_id, start_text),
        ).fetchone()[0]
        below_cost_note = None
        if sales_in_range == 0:
            below_cost_note = "Not enough data: no sales in the last " + str(LOOKBACK_DAYS) + " days."

        summary = {
            "unsold_value": round(sum(i["stock_value"] for i in unsold_items), 2),
            "expired_value": round(sum(i["stock_value"] for i in expired_items), 2),
            "near_expiry_value": round(sum(i["stock_value"] for i in near_expiry_items), 2),
            "pending_credit": pending_credit,
            "below_cost_loss": below_cost_loss,
        }
        return render_template(
            "insights_money_leaks.html",
            has_products=has_products, summary=summary,
            unsold_items=unsold_items, unsold_note=unsold_note,
            unknown_age_count=unknown_age_count,
            expired_items=expired_items, near_expiry_items=near_expiry_items,
            expiry_note=expiry_note,
            top_dues=top_dues, dues_count=len(due_rows), credit_note=credit_note,
            below_cost_items=below_cost_items, below_cost_unchecked=below_cost_unchecked,
            below_cost_note=below_cost_note,
            stuck_days=STUCK_DAYS, expiry_days=EXPIRY_DAYS, lookback_days=LOOKBACK_DAYS,
        )

    # ---------- /insights/margin ----------
    @app.route("/insights/margin")
    @login_required
    @role_required("owner")
    def insights_margin():
        db = get_db()
        shop_id = get_shop_id()

        products = db.execute(
            "SELECT id, name, unit, cost_price, selling_price, mrp "
            "FROM products WHERE shop_id = ?",
            (shop_id,),
        ).fetchall()
        # Every stock-in that has a unit cost, oldest first (date, then id)
        entries = db.execute(
            "SELECT product_id, unit_cost, date FROM stock_entries "
            "WHERE shop_id = ? AND type = 'in' AND unit_cost IS NOT NULL AND unit_cost > 0 "
            "ORDER BY product_id, date, id",
            (shop_id,),
        ).fetchall()
        costs = {}
        for e in entries:
            costs.setdefault(e["product_id"], []).append(e)

        rows = []
        compared_count = single_cost_count = no_cost_count = 0
        for p in products:
            history = costs.get(p["id"], [])
            if not history:
                no_cost_count += 1
                continue
            if len(history) < 2:
                single_cost_count += 1
                continue
            compared_count += 1

            old, new = history[-2], history[-1]          # the cost before, and the latest
            old_cost, new_cost = old["unit_cost"], new["unit_cost"]
            selling = p["selling_price"] or 0
            if new_cost <= old_cost or selling <= 0:     # cost did not rise: nothing to guard
                continue

            # margin as a percent of the selling price, using today's selling price for both
            old_margin = (selling - old_cost) / selling * 100
            new_margin = (selling - new_cost) / selling * 100
            if new_margin >= old_margin:
                continue

            suggested, above_mrp = None, False
            if old_margin > 0:
                # price that keeps the old margin %:  new_cost / (1 - old margin)
                suggested = math.ceil(round(selling * new_cost / old_cost, 2))
                above_mrp = bool(p["mrp"]) and suggested > p["mrp"]

            reason = ("Cost rose from " + fmt(old_cost) + " to " + fmt(new_cost) + " ("
                      + "+" + str(round((new_cost - old_cost) / old_cost * 100, 1)) + "%). "
                      "At selling price " + fmt(selling) + ", margin fell from "
                      + str(round(old_margin, 1)) + "% to " + str(round(new_margin, 1)) + "%.")
            if suggested is not None:
                reason += (" To keep " + str(round(old_margin, 1)) + "%, sell at "
                           + str(suggested) + ".")
            else:
                reason += " The old margin was not above 0, so no price is suggested."

            rows.append({
                "id": p["id"], "name": p["name"], "unit": p["unit"],
                "old_cost": old_cost, "old_cost_date": old["date"],
                "new_cost": new_cost, "new_cost_date": new["date"],
                "cost_change_percent": round((new_cost - old_cost) / old_cost * 100, 1),
                "selling_price": selling, "mrp": p["mrp"],
                "old_margin_percent": round(old_margin, 1),
                "new_margin_percent": round(new_margin, 1),
                "margin_drop": round(old_margin - new_margin, 1),
                "suggested_price": suggested, "above_mrp": above_mrp,
                "selling_below_cost": selling < new_cost,
                "catalog_cost": p["cost_price"],
                "cost_price_outdated": (p["cost_price"] or 0) != new_cost,
                "reason": reason,
            })
        rows.sort(key=lambda r: r["margin_drop"], reverse=True)

        note = None
        if compared_count == 0:
            note = ("Not enough data: Margin Guard needs at least two stock-in entries "
                    "with a unit cost for the same product.")
        return render_template("insights_margin.html", rows=rows, note=note,
                               compared_count=compared_count,
                               single_cost_count=single_cost_count,
                               no_cost_count=no_cost_count)

    # ---------- /insights/markdown ----------
    @app.route("/insights/markdown")
    @login_required
    @role_required("owner")
    def insights_markdown():
        db = get_db()
        suggestions, skipped, history = markdown_rows(db, get_shop_id())

        data_note = None
        if not suggestions and not skipped:
            data_note = ("No product with stock expires in the next "
                         + str(EXPIRY_DAYS) + " days.")
        elif history is None or history < MIN_HISTORY_DAYS:
            data_note = ("Not enough data: the shop needs at least " + str(MIN_HISTORY_DAYS)
                         + " days of sales history before discounts can be suggested.")
        return render_template("insights_markdown.html", suggestions=suggestions,
                               skipped=skipped, history_days=history, data_note=data_note,
                               expiry_days=EXPIRY_DAYS, min_history_days=MIN_HISTORY_DAYS)
