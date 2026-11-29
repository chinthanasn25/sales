# combos.py - bought-together items: owner report + JSON for the storefront
from datetime import datetime, timedelta

from flask import render_template, request, jsonify, session, flash

from helpers import get_db, get_shop_id, login_required, role_required
from products import to_int
from insights import markdown_prices          # last-day deal prices (module 7)
from requests_votes import public_shop        # customers may use public shops only
from storefront import reserved_map           # stock already promised in open orders

# ---- rules in ONE place. They say how much data is enough, NOT how demand changes ----
DEFAULT_DAYS = 90
MIN_DAYS, MAX_DAYS = 7, 180
MIN_BILLS = 30           # least bills in the period before we show any pair
MIN_MULTI_BILLS = 10     # least bills with 2 or more different items
MIN_TOGETHER = 3         # a pair must appear together in at least this many bills
MIN_LIFT = 1.2           # together at least 1.2 times more often than by chance
MAX_PAIRS = 20


def read_days():
    text = request.args.get("days", "").strip()
    if not text:
        return DEFAULT_DAYS, None
    try:
        n = int(text)
    except ValueError:
        return DEFAULT_DAYS, "Days must be a whole number. Showing " + str(DEFAULT_DAYS) + " days."
    if n < MIN_DAYS or n > MAX_DAYS:
        return DEFAULT_DAYS, ("Days must be between " + str(MIN_DAYS) + " and " + str(MAX_DAYS)
                              + ". Showing " + str(DEFAULT_DAYS) + " days.")
    return n, None


def find_pairs(db, shop_id, days):
    # Counts how many bills contain each pair of items. Returns (pairs, info).
    today = datetime.now().date()
    d_from = (today - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    d_to = today.strftime("%Y-%m-%d")
    where = "s.shop_id = ? AND substr(s.date_time, 1, 10) BETWEEN ? AND ?"
    args = (shop_id, d_from, d_to)

    total = db.execute("SELECT COUNT(*) FROM sales s WHERE " + where, args).fetchone()[0]
    multi = db.execute(
        "SELECT COUNT(*) FROM (SELECT si.sale_id FROM sale_items si "
        "JOIN sales s ON s.id = si.sale_id WHERE " + where +
        " GROUP BY si.sale_id HAVING COUNT(DISTINCT si.product_id) >= 2)", args).fetchone()[0]
    info = {"days": days, "date_from": d_from, "date_to": d_to,
            "total_bills": total, "multi_item_bills": multi, "note": None}

    if total < MIN_BILLS or multi < MIN_MULTI_BILLS:
        info["note"] = ("Not enough data: combos need at least " + str(MIN_BILLS) + " bills, and at least "
                        + str(MIN_MULTI_BILLS) + " of them with 2 or more different items. This period has "
                        + str(total) + " bills, " + str(multi) + " with 2 or more items.")
        return [], info

    bills_of = {r["product_id"]: r["bills"] for r in db.execute(
        "SELECT si.product_id, COUNT(DISTINCT si.sale_id) AS bills FROM sale_items si "
        "JOIN sales s ON s.id = si.sale_id WHERE " + where + " GROUP BY si.product_id", args).fetchall()}

    rows = db.execute(
        "SELECT a.product_id AS a_id, b.product_id AS b_id, COUNT(DISTINCT a.sale_id) AS together "
        "FROM sale_items a JOIN sale_items b ON b.sale_id = a.sale_id AND b.product_id > a.product_id "
        "JOIN sales s ON s.id = a.sale_id WHERE " + where +
        " GROUP BY a.product_id, b.product_id HAVING together >= ?",
        args + (MIN_TOGETHER,)).fetchall()

    pairs = []
    for r in rows:
        ba, bb, t = bills_of[r["a_id"]], bills_of[r["b_id"]], r["together"]
        lift = t * total / (ba * bb)             # together / what chance alone would give
        if lift < MIN_LIFT:
            continue
        pairs.append({"a_id": r["a_id"], "b_id": r["b_id"], "together": t, "bills_a": ba,
                      "bills_b": bb, "total": total, "lift": lift})
    pairs.sort(key=lambda p: (p["together"], p["lift"]), reverse=True)
    if not pairs:
        info["note"] = ("No strong pair found. Items in this shop's bills are not bought together "
                        "more often than by chance.")
    return pairs[:MAX_PAIRS], info


def product_map(db, shop_id):
    return {r["id"]: r for r in db.execute(
        "SELECT id, name, unit, selling_price, mrp, stock_qty, show_online, expiry_date "
        "FROM products WHERE shop_id = ?", (shop_id,)).fetchall()}


def offer_item(prod, deals, reserved, today_text):
    # One product as a customer sees it, or None if it cannot be offered now.
    if not prod["show_online"] or (prod["stock_qty"] or 0) <= 0:
        return None
    if prod["expiry_date"] and prod["expiry_date"] < today_text:
        return None
    if (prod["stock_qty"] or 0) - reserved.get(prod["id"], 0) <= 0:
        return None                                    # fully booked
    deal = deals.get(prod["id"])
    price = deal if deal is not None else prod["selling_price"]
    if not price:
        return None
    return {"id": prod["id"], "name": prod["name"], "unit": prod["unit"], "mrp": prod["mrp"],
            "price_to_pay": price, "last_day_deal": deal is not None}


def register(app):

    # ---------- /insights/combos (owner) ----------
    @app.route("/insights/combos")
    @login_required
    @role_required("owner")
    def insights_combos():
        db = get_db()
        shop_id = get_shop_id()
        days, error = read_days()
        if error:
            flash(error, "info")
        pairs, info = find_pairs(db, shop_id, days)
        products = product_map(db, shop_id)

        combos = []
        for p in pairs:
            a, b = products.get(p["a_id"]), products.get(p["b_id"])
            if a is None or b is None:
                continue
            conf_ab = round(p["together"] / p["bills_a"] * 100, 1)
            conf_ba = round(p["together"] / p["bills_b"] * 100, 1)
            lift = round(p["lift"], 2)
            combos.append({
                "a_id": a["id"], "a_name": a["name"], "a_unit": a["unit"], "a_price": a["selling_price"],
                "b_id": b["id"], "b_name": b["name"], "b_unit": b["unit"], "b_price": b["selling_price"],
                "together": p["together"], "bills_a": p["bills_a"], "bills_b": p["bills_b"],
                "support_percent": round(p["together"] / p["total"] * 100, 1),
                "conf_a_to_b": conf_ab, "conf_b_to_a": conf_ba, "lift": lift,
                "bundle_price": round((a["selling_price"] or 0) + (b["selling_price"] or 0), 2),
                "both_in_stock": (a["stock_qty"] or 0) > 0 and (b["stock_qty"] or 0) > 0,
                "both_online": bool(a["show_online"] and b["show_online"]),
                "reason": ("Bought together in " + str(p["together"]) + " bills. "
                           + str(conf_ab) + "% of the " + str(p["bills_a"]) + " bills with "
                           + a["name"] + " also had " + b["name"] + ", and " + str(conf_ba)
                           + "% of the " + str(p["bills_b"]) + " bills with " + b["name"]
                           + " also had " + a["name"] + ". They appear together " + str(lift)
                           + " times more often than by chance."),
            })
        return render_template("insights_combos.html", combos=combos, info=info,
                               note=info["note"], days=days, min_days=MIN_DAYS, max_days=MAX_DAYS,
                               rules={"min_bills": MIN_BILLS, "min_multi_bills": MIN_MULTI_BILLS,
                                      "min_together": MIN_TOGETHER, "min_lift": MIN_LIFT})

    # ---------- /api/combos (JSON for the storefront) ----------
    @app.route("/api/combos")
    @login_required
    def api_combos():
        db = get_db()
        if session.get("role") == "customer":
            shop_id = to_int(request.args.get("shop_id"))     # customers: a PUBLIC shop only
            if shop_id is None or public_shop(db, shop_id) is None:
                return jsonify({"combos": [], "error": "Shop not found."}), 404
        else:
            shop_id = get_shop_id()                           # owner and staff: their own shop
        only = to_int(request.args.get("product_id"))

        pairs, info = find_pairs(db, shop_id, DEFAULT_DAYS)
        products = product_map(db, shop_id)
        reserved = reserved_map(db, shop_id)
        deals = markdown_prices(db, shop_id)
        today_text = datetime.now().strftime("%Y-%m-%d")

        out = []
        for p in pairs:
            if only is not None and only not in (p["a_id"], p["b_id"]):
                continue
            a, b = products.get(p["a_id"]), products.get(p["b_id"])
            if a is None or b is None:
                continue
            items = [offer_item(a, deals, reserved, today_text), offer_item(b, deals, reserved, today_text)]
            if None in items:
                continue                                      # both must be on sale right now
            out.append({"items": items,
                        "bundle_price": round(sum(i["price_to_pay"] for i in items), 2),
                        "message": "Often bought together"})
            if len(out) == 5:
                break
        return jsonify({"combos": out})                       # no counts or costs are sent out
