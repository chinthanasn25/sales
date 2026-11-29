# stock_loss.py - Stock Loss report (owner only)
from datetime import datetime, timedelta

from flask import render_template, request, flash

from helpers import get_db, get_shop_id, login_required, role_required
from reports import parse_date          # same date checker as the reports

DEFAULT_DAYS = 90


def read_range():
    # ?from= and ?to= (YYYY-MM-DD). Default: the last 90 days. Returns (from, to, error).
    today = datetime.now().date()
    text_from = request.args.get("from", "").strip()
    text_to = request.args.get("to", "").strip()

    d_to = parse_date(text_to) if text_to else today.strftime("%Y-%m-%d")
    d_from = None
    if d_to is not None:
        if text_from:
            d_from = parse_date(text_from)
        else:
            end = datetime.strptime(d_to, "%Y-%m-%d").date()
            d_from = (end - timedelta(days=DEFAULT_DAYS - 1)).strftime("%Y-%m-%d")

    error = None
    if d_from is None or d_to is None:
        error = "Dates must look like 2026-11-24."
    elif d_from > d_to:
        error = "The From date is after the To date."
    if error:                                   # fall back to the default range
        d_to = today.strftime("%Y-%m-%d")
        d_from = (today - timedelta(days=DEFAULT_DAYS - 1)).strftime("%Y-%m-%d")
    return d_from, d_to, error


def register(app):

    @app.route("/insights/stock-loss")
    @login_required
    @role_required("owner")
    def insights_stock_loss():
        db = get_db()
        shop_id = get_shop_id()
        d_from, d_to, error = read_range()
        if error:
            flash(error, "error")

        # 1. Per product: quantity lost and found by corrections in the range
        rows = db.execute(
            "SELECT p.id, p.name, p.unit, p.cost_price, COUNT(*) AS corrections, "
            "ROUND(SUM(CASE WHEN e.qty < 0 THEN -e.qty ELSE 0 END), 2) AS lost_qty, "
            "ROUND(SUM(CASE WHEN e.qty > 0 THEN e.qty ELSE 0 END), 2) AS found_qty "
            "FROM stock_entries e JOIN products p ON p.id = e.product_id AND p.shop_id = e.shop_id "
            "WHERE e.shop_id = ? AND e.type = 'adjust' AND e.date BETWEEN ? AND ? "
            "GROUP BY p.id",
            (shop_id, d_from, d_to),
        ).fetchall()

        by_product, no_cost_count = [], 0
        for r in rows:
            cost = r["cost_price"] or 0
            item = dict(r)
            item["loss_value"] = round(r["lost_qty"] * cost, 2)
            item["found_value"] = round(r["found_qty"] * cost, 2)
            item["no_cost"] = (not r["cost_price"]) and r["lost_qty"] > 0
            if item["no_cost"]:
                no_cost_count += 1               # its loss counts as 0, so we warn
            by_product.append(item)
        by_product.sort(key=lambda x: (x["loss_value"], x["lost_qty"]), reverse=True)

        loss_value = round(sum(i["loss_value"] for i in by_product), 2)
        found_value = round(sum(i["found_value"] for i in by_product), 2)
        summary = {"loss_value": loss_value, "found_value": found_value,
                   "net_loss": round(loss_value - found_value, 2),
                   "corrections": sum(i["corrections"] for i in by_product),
                   "products_affected": sum(1 for i in by_product if i["lost_qty"] > 0)}

        # 2. Per month (same cost rule, so the totals match)
        by_month = db.execute(
            "SELECT substr(e.date, 1, 7) AS month, "
            "ROUND(SUM(CASE WHEN e.qty < 0 THEN -e.qty * COALESCE(p.cost_price, 0) ELSE 0 END), 2) AS loss_value, "
            "ROUND(SUM(CASE WHEN e.qty > 0 THEN e.qty * COALESCE(p.cost_price, 0) ELSE 0 END), 2) AS found_value "
            "FROM stock_entries e JOIN products p ON p.id = e.product_id AND p.shop_id = e.shop_id "
            "WHERE e.shop_id = ? AND e.type = 'adjust' AND e.date BETWEEN ? AND ? "
            "GROUP BY month ORDER BY month",
            (shop_id, d_from, d_to),
        ).fetchall()

        # 3. The latest 20 loss entries, with the owner's own note
        recent = []
        for r in db.execute(
            "SELECT e.date, e.qty, e.note, p.name, p.unit, p.cost_price, u.name AS user_name "
            "FROM stock_entries e JOIN products p ON p.id = e.product_id AND p.shop_id = e.shop_id "
            "LEFT JOIN users u ON u.id = e.user_id "
            "WHERE e.shop_id = ? AND e.type = 'adjust' AND e.qty < 0 AND e.date BETWEEN ? AND ? "
            "ORDER BY e.id DESC LIMIT 20",
            (shop_id, d_from, d_to),
        ).fetchall():
            item = dict(r)
            item["lost_qty"] = round(-r["qty"], 2)
            item["loss_value"] = round(-r["qty"] * (r["cost_price"] or 0), 2)
            recent.append(item)

        note = None
        if not by_product:
            ever = db.execute(
                "SELECT COUNT(*) FROM stock_entries WHERE shop_id = ? AND type = 'adjust'",
                (shop_id,),
            ).fetchone()[0]
            note = ("Not enough data: no stock corrections in this period."
                    if ever else
                    "Not enough data: no stock corrections recorded yet. Use Stock adjust "
                    "after each physical count.")

        return render_template("insights_stock_loss.html", summary=summary,
                               by_product=by_product, by_month=by_month, recent=recent,
                               note=note, no_cost_count=no_cost_count,
                               date_from=d_from, date_to=d_to)
