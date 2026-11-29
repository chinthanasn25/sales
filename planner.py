# planner.py - Smart Reorder Planner (owner only)
# The ONLY file that uses pandas and scikit-learn.
import math
import re
from datetime import datetime, timedelta
from urllib.parse import quote

import numpy as np
import pandas as pd
from flask import render_template, request, flash
from sklearn.linear_model import LinearRegression

from helpers import get_db, get_shop_id, login_required, role_required
from insights import STUCK_DAYS, EXPIRY_DAYS, to_date, fmt   # same 30 and 7 day rules
from requests_votes import request_demand, name_key          # accepted customer requests
from storefront import reserved_map                          # quantity booked in open orders

# ---- rules in ONE place. These say "how much data is enough", NOT how much demand rises ----
LOOKBACK_DAYS = 90       # real sales used
DEFAULT_DAYS = 7
MAX_DAYS = 14
MIN_RATIO_DAYS = 14      # below this: simple average only (two of every weekday)
MIN_SAME_WEEKDAY = 2     # a weekday ratio needs this many past days of that weekday
MIN_FLAG_DAYS = 3        # a holiday / payday ratio needs this many past flagged days
MIN_NORMAL_DAYS = 7      # ...and this many normal days to compare with
REGRESSION_DAYS = 28     # try LinearRegression from this much history
HOLDOUT_DAYS = 7         # last days hidden to test the models
BETTER_BY = 0.9          # regression must cut the error by at least 10% to be used

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
EFFECTS = (("long_weekend", "Long weekend"), ("holiday", "Holiday or festival"),
           ("payday", "Payday week"))


# ---------- small helper functions ----------

def read_days():
    text = request.args.get("days", "").strip()
    if text == "":
        return DEFAULT_DAYS, None
    try:
        days = int(text)
    except ValueError:
        return DEFAULT_DAYS, "Days must be a whole number. Showing " + str(DEFAULT_DAYS) + " days."
    if days < 1:
        return DEFAULT_DAYS, "Days must be at least 1. Showing " + str(DEFAULT_DAYS) + " days."
    if days > MAX_DAYS:
        return MAX_DAYS, "The plan looks at most " + str(MAX_DAYS) + " days ahead. Showing " + str(MAX_DAYS) + " days."
    return days, None


def day_flags(day, holiday_set, long_set):
    text = day.strftime("%Y-%m-%d")
    return {"holiday": text in holiday_set, "long_weekend": text in long_set,
            "payday": day.day <= 7}                      # payday week = first 7 days of the month


def round_up(qty, unit):
    if unit == "pcs":
        return math.ceil(qty - 1e-9)                     # whole pieces
    return math.ceil(qty * 10 - 1e-9) / 10               # 0.1 kg or litre


def whatsapp_number(phone):
    # Phone text -> digits with country code for wa.me, or None if it is not usable.
    if not phone:
        return None
    digits = re.sub(r"\D", "", phone)
    if phone.strip().startswith("+"):                    # the shopkeeper typed a country code
        return digits if 10 <= len(digits) <= 15 else None
    if len(digits) == 10:
        return "91" + digits                             # Indian 10-digit number
    if len(digits) == 11 and digits.startswith("0"):
        return "91" + digits[1:]
    if len(digits) == 12 and digits.startswith("91"):
        return digits
    return None


def effect_sentence(items):
    # items = [(label, ratio), ...] -> "Long weekend + payday week: higher demand (...)"
    ratios = [r for _, r in items]
    if all(r > 1.05 for r in ratios):
        word = "higher"
    elif all(r < 0.95 for r in ratios):
        word = "lower"
    elif all(0.95 <= r <= 1.05 for r in ratios):
        word = "about the same"
    else:
        word = "mixed"
    names = " + ".join(label.lower() for label, _ in items).capitalize()
    numbers = ", ".join("x" + str(round(r, 2)) for _, r in items)
    return names + ": " + word + " demand (" + numbers + "), based on this shop's past sales."


# ---------- the learning part ----------

def learn_ratios(daily, holiday_set, long_set):
    # daily = pandas Series: index = dates, value = the shop's rupee sales that day.
    # Step 1: weekday ratio = average of that weekday / average of all days.
    # Step 2: remove the weekday pattern, then compare flagged days with normal days.
    out = {"days": len(daily), "weekday": {}, "effects": {}, "counts": {}}
    if len(daily) < MIN_RATIO_DAYS or float(daily.mean()) <= 0:
        return out                                        # too little to learn: nothing invented
    overall = float(daily.mean())
    weekdays = np.asarray(daily.index.dayofweek)
    values = daily.to_numpy(dtype=float)

    for d in range(7):
        picked = values[weekdays == d]
        if len(picked) >= MIN_SAME_WEEKDAY:
            out["weekday"][d] = float(picked.mean()) / overall

    factors = np.array([out["weekday"].get(int(d), 1.0) for d in weekdays])
    usable = factors > 0                                  # skip weekdays the shop is closed
    adjusted = values[usable] / factors[usable]
    dates = daily.index[usable]
    texts = dates.strftime("%Y-%m-%d")
    masks = {
        "holiday": np.asarray(texts.isin(sorted(holiday_set))),
        "long_weekend": np.asarray(texts.isin(sorted(long_set))),
        "payday": np.asarray(dates.day <= 7),
    }
    for name, mask in masks.items():
        with_flag, without = adjusted[mask], adjusted[~mask]
        out["counts"][name] = (int(len(with_flag)), int(len(without)))
        if (len(with_flag) >= MIN_FLAG_DAYS and len(without) >= MIN_NORMAL_DAYS
                and float(without.mean()) > 0):
            out["effects"][name] = float(with_flag.mean()) / float(without.mean())
    return out


def ratio_factor(day, ratios, holiday_set, long_set):
    # Number to multiply the product's daily average by, for one day
    factor = ratios["weekday"].get(day.weekday(), 1.0)
    for name, on in day_flags(day, holiday_set, long_set).items():
        if on and name in ratios["effects"]:
            factor *= ratios["effects"][name]
    return factor


def build_features(index, holiday_set, long_set):
    # One row per day, numbers only: this is what LinearRegression learns from
    texts = index.strftime("%Y-%m-%d")
    cols = {}
    for d in range(6):                                    # Monday..Saturday. Sunday = the base
        cols["weekday_" + str(d)] = (np.asarray(index.dayofweek) == d).astype(int)
    cols["holiday"] = np.asarray(texts.isin(sorted(holiday_set))).astype(int)
    cols["long_weekend"] = np.asarray(texts.isin(sorted(long_set))).astype(int)
    cols["payday"] = (np.asarray(index.day) <= 7).astype(int)
    return pd.DataFrame(cols, index=index)


def try_regression(series, ctx):
    # Train on all but the last 7 days. Both methods predict those 7 days. Compare errors.
    X = build_features(series.index, ctx["holiday_set"], ctx["long_set"])
    y = series.to_numpy(dtype=float)
    split = len(series) - HOLDOUT_DAYS
    X_train, X_test = X.iloc[:split], X.iloc[split:]
    y_train, y_test = y[:split], y[split:]
    if y_train.sum() <= 0:
        return None
    keep = [c for c in X.columns if X_train[c].nunique() > 1]   # drop columns that never change
    if not keep:
        return None

    model = LinearRegression().fit(X_train[keep], y_train)
    reg_pred = np.clip(model.predict(X_test[keep]), 0, None)    # sales cannot be negative

    # ratio method on the same 7 days, learned from the training period only
    train_shop = ctx["shop_daily"].loc[:series.index[split - 1]]
    ratios_train = learn_ratios(train_shop, ctx["holiday_set"], ctx["long_set"])
    base_train = float(y_train.mean())
    ratio_pred = np.array([base_train * ratio_factor(d, ratios_train, ctx["holiday_set"],
                                                     ctx["long_set"]) for d in X_test.index])

    mae_reg = float(np.mean(np.abs(reg_pred - y_test)))        # average error, units a day
    mae_ratio = float(np.mean(np.abs(ratio_pred - y_test)))
    if not mae_reg < mae_ratio * BETTER_BY:                    # keep the simpler method
        return {"use": False, "mae_reg": mae_reg, "mae_ratio": mae_ratio}

    keep_all = [c for c in X.columns if X[c].nunique() > 1]
    final = LinearRegression().fit(X[keep_all], y)             # refit on ALL the days
    return {"use": True, "model": final, "keep": keep_all,
            "mae_reg": mae_reg, "mae_ratio": mae_ratio}


def forecast_history(series, unit, ctx):
    # One product's forecast for the plan window, from its own daily sales.
    n = len(series)
    if n < 1:
        return None
    avg = float(series.sum()) / n
    if n < MIN_RATIO_DAYS:
        return {"method": "average", "qty": avg * len(ctx["horizon"]), "history_days": n,
                "avg": avg,
                "reason": "Not enough history, using a simple average (" + str(n)
                          + " days of sales, about " + fmt(avg) + " " + unit + " a day)."}

    tried = try_regression(series, ctx) if n >= REGRESSION_DAYS else None
    if tried is not None and tried["use"]:
        model, keep = tried["model"], tried["keep"]
        pred = np.clip(model.predict(ctx["future_X"][keep]), 0, None)
        coef = dict(zip(keep, [float(c) for c in model.coef_]))
        parts = ["Regression on " + str(n) + " days of this product's own sales. It predicted "
                 "the last " + str(HOLDOUT_DAYS) + " days better than the ratio method (average "
                 "error " + fmt(tried["mae_reg"]) + " against " + fmt(tried["mae_ratio"])
                 + " " + unit + " a day)."]
        for key, label in EFFECTS:
            if key in ctx["effects_in_plan"]:
                if key in coef and abs(coef[key]) < 0.05:
                    parts.append(label + " in the plan: no clear effect on this product's sales.")
                elif key in coef:
                    more = "more" if coef[key] >= 0 else "less"
                    parts.append(label + " in the plan: this product sold about "
                                 + fmt(abs(coef[key])) + " " + unit + " a day " + more
                                 + " on such days.")
                else:
                    parts.append(label + " is in the plan, but this product's history has no "
                                 "clear example of it, so no effect was learned.")
        return {"method": "regression", "qty": float(pred.sum()), "history_days": n,
                "avg": avg, "reason": " ".join(parts)}

    ratios = ctx["ratios"]
    factors = [ratio_factor(d, ratios, ctx["holiday_set"], ctx["long_set"]) for d in ctx["horizon"]]
    parts = ["Sold about " + fmt(avg) + " " + unit + " a day over " + str(n) + " days."]
    if ratios["weekday"]:
        parts.append("Adjusted by this shop's own weekday pattern.")
    learned = [(label, ratios["effects"][key]) for key, label in EFFECTS
               if key in ctx["effects_in_plan"] and key in ratios["effects"]]
    if learned:
        parts.append(effect_sentence(learned))
    for key, label in EFFECTS:
        if key in ctx["effects_in_plan"] and key not in ratios["effects"]:
            parts.append(label + " is in the plan, but this shop's history has too few such "
                         "days to learn from, so no change was made for it.")
    if tried is not None and not tried["use"]:
        parts.append("Regression was tried, but the ratio method predicted the last "
                     + str(HOLDOUT_DAYS) + " days about as well (error "
                     + fmt(tried["mae_ratio"]) + " against " + fmt(tried["mae_reg"])
                     + " " + unit + " a day), so the simpler method is used.")
    return {"method": "ratio", "qty": avg * sum(factors), "history_days": n,
            "avg": avg, "reason": " ".join(parts)}


def product_series(sales_by_day, created_text, ctx):
    # Daily units from the product's start to yesterday, zero on days with no sale.
    start = sales_by_day.index.min().date()               # first sale
    created = to_date(created_text)
    if created is not None and created < start:
        start = created                                   # it was on the shelf before its first sale
    start = max(start, ctx["shop_first"], ctx["window_start"])   # never before the shop's own history
    if start > ctx["yesterday"]:
        return None
    index = pd.date_range(pd.Timestamp(start), pd.Timestamp(ctx["yesterday"]))
    return sales_by_day.reindex(index, fill_value=0.0)


# ---------- one product -> order line, held back, or no order needed ----------

def plan_product(p, by_product, demand, reserved, ctx):
    today = ctx["today"]
    unit = p["unit"]
    stock = float(p["stock_qty"] or 0)
    level = float(p["reorder_level"] or 0)
    request_info = demand.get(name_key(p["name"]))
    request_qty = float(request_info["total_qty"]) if request_info else 0.0

    base = {
        "product_id": p["id"], "name": p["name"], "unit": unit, "stock_qty": stock,
        "reorder_level": level, "expiry_date": p["expiry_date"],
        "supplier_id": p["supplier_id"], "supplier_name": p["supplier_name"],
        "supplier_phone": p["supplier_phone"],
        "reserved_qty": reserved.get(p["id"], 0), "request_qty": request_qty,
    }
    notes = []

    # 1. Expired or near-expiry stock: hold back
    expiry = to_date(p["expiry_date"])
    if expiry is not None:
        days_left = (expiry - today).days
        if stock > 0 and days_left < 0:
            return "held", dict(base, kind="expiry", reason="Expired on " + p["expiry_date"]
                                + " and still in stock. Remove it. Do not reorder.")
        if stock > 0 and days_left <= EXPIRY_DAYS:
            return "held", dict(base, kind="expiry", reason="Expires in " + str(days_left)
                                + " day(s), on " + p["expiry_date"] + ". Sell the current stock "
                                "first. Ordering more now risks waste.")
        if stock <= 0 and days_left < 0:
            notes.append("The saved expiry date (" + p["expiry_date"] + ") has passed. "
                         "Update it when new stock comes in.")

    # 2. Sales history
    sales = by_product.get(p["id"])
    last_sale = sales.index.max().date() if sales is not None else None
    forecast, avg, method, history_days = 0.0, None, "requests only", 0
    parts = []

    if last_sale is None:
        if request_qty <= 0:
            reason = "No sale in the last " + str(LOOKBACK_DAYS) + " days, so there is nothing to forecast from."
            if level > 0 and stock <= level:
                reason += " Stock is at or below your reorder level, so decide by hand."
            return "held", dict(base, kind="no_sales", reason=reason)
        parts.append("No sales history. This order is based only on accepted customer requests.")
    else:
        idle = (today - last_sale).days
        series = product_series(sales, p["created_at"], ctx) if idle < STUCK_DAYS else None
        if idle >= STUCK_DAYS:
            if request_qty <= 0:
                return "held", dict(base, kind="not_selling", reason="Not selling: the last sale "
                                    "was " + str(idle) + " days ago. Do not reorder.")
            parts.append("Not selling for " + str(idle) + " days, so nothing is forecast from "
                         "history. This order is based only on accepted customer requests.")
        elif series is None:
            if request_qty <= 0:
                return "held", dict(base, kind="no_history", reason="Not enough history: the "
                                    "first sale was today. Check again tomorrow.")
            parts.append("The first sale was today, so there is not enough history. This order "
                         "is based only on accepted customer requests.")
        else:
            h = forecast_history(series, unit, ctx)
            forecast, avg, method, history_days = h["qty"], h["avg"], h["method"], h["history_days"]
            parts.append(h["reason"])

    # 3. The order: forecast + requests + reorder level - stock
    need = forecast + request_qty + level - stock
    if need <= 1e-9:
        return "ok", None                                  # stock is enough
    order_qty = round_up(need, unit)
    if request_qty > 0:
        parts.append("Customers asked for " + fmt(request_qty) + " " + unit + " ("
                     + str(request_info["votes"]) + " votes, accepted by you).")
    parts.append("Order = forecast " + fmt(forecast) + " + requests " + fmt(request_qty)
                 + " + reorder level " + fmt(level) + " - stock " + fmt(stock) + " = "
                 + fmt(need) + ", rounded up to " + fmt(order_qty) + ".")
    parts.extend(notes)
    return "line", dict(base, method=method, history_days=history_days,
                        avg_per_day=round(avg, 2) if avg is not None else None,
                        forecast_qty=round(forecast, 2), order_qty=order_qty,
                        reason=" ".join(parts))


def make_group(supplier_id, name, phone, lines, shop_name):
    group = {"supplier_id": supplier_id, "supplier_name": name or "No supplier saved",
             "supplier_phone": phone, "lines": lines, "line_count": len(lines),
             "message_text": None, "whatsapp_url": None, "whatsapp_note": None}
    if supplier_id is None:
        group["whatsapp_note"] = "These products have no supplier. Choose a supplier for each in Products."
        return group
    order_lines = ["- " + l["name"] + ": " + fmt(l["order_qty"]) + " " + l["unit"] for l in lines]
    text = ("Hello " + name + ",\nOrder from " + shop_name + ":\n" + "\n".join(order_lines)
            + "\nPlease confirm the price and delivery time. Thank you.")
    group["message_text"] = text
    number = whatsapp_number(phone)
    if number is None:
        group["whatsapp_note"] = "No usable phone number saved for this supplier. Copy the message and send it yourself."
        return group
    url = "https://wa.me/" + number + "?text=" + quote(text, safe="")
    if len(url) > 2000:
        group["whatsapp_note"] = "The list is too long for one WhatsApp link. Copy the message instead."
    else:
        group["whatsapp_url"] = url
    return group


def register(app):

    # ---------- /insights/reorder ----------
    @app.route("/insights/reorder")
    @login_required
    @role_required("owner")
    def insights_reorder():
        db = get_db()
        shop_id = get_shop_id()
        days, days_error = read_days()
        if days_error:
            flash(days_error, "info")

        today = datetime.now().date()
        yesterday = today - timedelta(days=1)             # today is not finished, so not used to learn
        window_start = today - timedelta(days=LOOKBACK_DAYS - 1)
        horizon = [today + timedelta(days=i) for i in range(1, days + 1)]   # tomorrow onwards
        fmt_day = lambda d: d.strftime("%Y-%m-%d")

        shop = db.execute("SELECT * FROM shops WHERE id = ?", (shop_id,)).fetchone()

        # Holidays (shared table, no shop_id): the history window plus the plan window
        hol_rows = db.execute(
            "SELECT date, name, kind FROM holidays WHERE date >= ? AND date <= ? ORDER BY date",
            (fmt_day(window_start), fmt_day(horizon[-1])),
        ).fetchall()
        holiday_set = {r["date"] for r in hol_rows if r["kind"] in ("public", "festival")}
        long_set = {r["date"] for r in hol_rows if r["kind"] == "long_weekend"}
        holiday_names = {}
        for r in hol_rows:
            holiday_names.setdefault(r["date"], r["name"])
        holidays_total = db.execute("SELECT COUNT(*) FROM holidays").fetchone()[0]

        # The shop's real sales per product per day, last 90 days
        rows = db.execute(
            "SELECT si.product_id, substr(s.date_time, 1, 10) AS day, "
            "ROUND(SUM(si.qty), 2) AS qty, ROUND(SUM(si.line_total), 2) AS revenue "
            "FROM sale_items si JOIN sales s ON s.id = si.sale_id "
            "WHERE s.shop_id = ? AND substr(s.date_time, 1, 10) BETWEEN ? AND ? "
            "GROUP BY si.product_id, day",
            (shop_id, fmt_day(window_start), fmt_day(today)),
        ).fetchall()

        df = None
        if rows:
            df = pd.DataFrame([dict(r) for r in rows])
            df["day"] = pd.to_datetime(df["day"], errors="coerce")
            df = df.dropna(subset=["day"])
            if df.empty:
                df = None

        by_product, shop_first = {}, today
        shop_daily = pd.Series(dtype=float)
        if df is not None:
            shop_first = df["day"].min().date()
            by_product = {int(pid): g.groupby("day")["qty"].sum() for pid, g in df.groupby("product_id")}
            revenue = df.groupby("day")["revenue"].sum()
            shop_index = pd.date_range(pd.Timestamp(shop_first), pd.Timestamp(yesterday))
            shop_daily = revenue.reindex(shop_index, fill_value=0.0)   # zero on days with no bill

        ratios = learn_ratios(shop_daily, holiday_set, long_set)

        # The plan window: which special days fall inside it
        calendar, effects_in_plan = [], set()
        for d in horizon:
            flags = day_flags(d, holiday_set, long_set)
            effects_in_plan.update(k for k, on in flags.items() if on)
            calendar.append({"date": fmt_day(d), "weekday": WEEKDAYS[d.weekday()],
                             "is_holiday": flags["holiday"], "is_long_weekend": flags["long_weekend"],
                             "is_payday": flags["payday"],
                             "holiday_name": holiday_names.get(fmt_day(d))})

        horizon_index = pd.DatetimeIndex([pd.Timestamp(d) for d in horizon])
        ctx = {
            "today": today, "yesterday": yesterday, "window_start": window_start,
            "shop_first": shop_first, "horizon": horizon, "shop_daily": shop_daily,
            "holiday_set": holiday_set, "long_set": long_set, "ratios": ratios,
            "effects_in_plan": effects_in_plan,
            "future_X": build_features(horizon_index, holiday_set, long_set),
        }

        products = db.execute(
            "SELECT p.id, p.name, p.unit, p.stock_qty, p.reorder_level, p.expiry_date, "
            "p.created_at, p.supplier_id, s.name AS supplier_name, s.phone AS supplier_phone "
            "FROM products p LEFT JOIN suppliers s ON s.id = p.supplier_id AND s.shop_id = p.shop_id "
            "WHERE p.shop_id = ? ORDER BY p.name",
            (shop_id,),
        ).fetchall()

        # Accepted customer requests (module 9)
        demand_rows = request_demand(db, shop_id)
        demand = {}
        for r in demand_rows:
            if r["name_key"] in demand:
                demand[r["name_key"]]["total_qty"] += r["total_qty"]
                demand[r["name_key"]]["votes"] += r["votes"]
            else:
                demand[r["name_key"]] = dict(r)
        product_keys = {name_key(p["name"]) for p in products}
        new_items = [{"request_id": r["request_id"], "item_name": r["item_name"],
                      "votes": r["votes"], "total_qty": r["total_qty"]}
                     for r in demand_rows if r["name_key"] not in product_keys]

        reserved = reserved_map(db, shop_id)

        lines, held_back, ok_count = [], [], 0
        for p in products:
            kind, item = plan_product(p, by_product, demand, reserved, ctx)
            if kind == "line":
                lines.append(item)
            elif kind == "held":
                held_back.append(item)
            else:
                ok_count += 1

        by_supplier = {}
        for line in lines:
            by_supplier.setdefault(line["supplier_id"], []).append(line)
        groups = [make_group(sid, ls[0]["supplier_name"], ls[0]["supplier_phone"], ls, shop["name"])
                  for sid, ls in by_supplier.items()]
        groups.sort(key=lambda g: (g["supplier_id"] is None, (g["supplier_name"] or "").lower()))

        data_notes = []
        if df is None:
            data_notes.append("Not enough data: no sales in the last " + str(LOOKBACK_DAYS)
                              + " days. The planner learns only from real bills, so nothing was forecast.")
        elif ratios["days"] < MIN_RATIO_DAYS:
            data_notes.append("Not enough history: this shop has " + str(ratios["days"])
                              + " days of finished sales (" + str(MIN_RATIO_DAYS) + " are needed to learn "
                              "weekday patterns). Products use a simple average.")
        if holidays_total == 0:
            data_notes.append("The holidays table is empty, so holiday and long weekend effects cannot be learned.")

        learned = {
            "history_days": ratios["days"],
            "weekday": [{"day": WEEKDAYS[d],
                         "ratio": round(ratios["weekday"][d], 2) if d in ratios["weekday"] else None}
                        for d in range(7)],
            "effects": [{"key": key, "label": label,
                         "ratio": round(ratios["effects"][key], 2) if key in ratios["effects"] else None,
                         "flag_days": ratios["counts"].get(key, (0, 0))[0],
                         "normal_days": ratios["counts"].get(key, (0, 0))[1],
                         "in_plan": key in effects_in_plan} for key, label in EFFECTS],
        }

        return render_template(
            "insights_reorder.html", shop=shop, days=days, max_days=MAX_DAYS,
            start_date=fmt_day(horizon[0]), end_date=fmt_day(horizon[-1]),
            lookback_days=LOOKBACK_DAYS, calendar=calendar, learned=learned,
            groups=groups, line_count=len(lines), held_back=held_back, new_items=new_items,
            ok_count=ok_count, data_notes=data_notes, stuck_days=STUCK_DAYS,
            expiry_days=EXPIRY_DAYS,
        )
