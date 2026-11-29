# rush_hours.py - Rush-hour view (owner only)
from flask import render_template, flash

from helpers import get_db, get_shop_id, login_required, role_required
from reports import read_range           # same ?from= ?to= rule: default = last 30 days

# ---- how much data is enough. These are NOT demand multipliers ----
MIN_BILLS = 20            # least bills before we give advice
MIN_OPEN_DAYS = 7         # ...on at least this many different days
MIN_WEEKDAY_BILLS = 5     # least bills for one weekday's peak hour
RUSH_SHARE = 0.7          # an hour is 'busy' if it has 70% or more of the busiest hour's bills

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def hour_label(h):
    return "%02d:00" % h


def ranges(hours):
    # [17, 18, 19, 22] -> ["17:00-20:00", "22:00-23:00"]
    groups = []
    for h in sorted(hours):
        if groups and h == groups[-1][1] + 1:
            groups[-1][1] = h
        else:
            groups.append([h, h])
    return [hour_label(a) + "-" + hour_label(b + 1) for a, b in groups]


def register(app):

    # ---------- /insights/rush-hours ----------
    @app.route("/insights/rush-hours")
    @login_required
    @role_required("owner")
    def insights_rush_hours():
        db = get_db()
        shop_id = get_shop_id()
        d_from, d_to, error = read_range()
        if error:
            flash(error, "error")

        # date_time is 'YYYY-MM-DD HH:MM': characters 12-13 are the hour.
        # strftime('%w') gives Sunday = 0, so we turn it into Monday = 0 below.
        rows = db.execute(
            "SELECT CAST(strftime('%w', substr(date_time, 1, 10)) AS INTEGER) AS dow, "
            "CAST(substr(date_time, 12, 2) AS INTEGER) AS hour, "
            "COUNT(*) AS bills, ROUND(COALESCE(SUM(total), 0), 2) AS total "
            "FROM sales WHERE shop_id = ? AND substr(date_time, 1, 10) BETWEEN ? AND ? "
            "AND length(date_time) >= 16 GROUP BY dow, hour",
            (shop_id, d_from, d_to),
        ).fetchall()

        # days on which the shop made at least one bill, counted per weekday
        day_rows = db.execute(
            "SELECT CAST(strftime('%w', d) AS INTEGER) AS dow, COUNT(*) AS n FROM ("
            "  SELECT DISTINCT substr(date_time, 1, 10) AS d FROM sales "
            "  WHERE shop_id = ? AND substr(date_time, 1, 10) BETWEEN ? AND ? "
            "  AND length(date_time) >= 16) GROUP BY dow",
            (shop_id, d_from, d_to),
        ).fetchall()

        bad_time_count = db.execute(
            "SELECT COUNT(*) FROM sales WHERE shop_id = ? "
            "AND substr(date_time, 1, 10) BETWEEN ? AND ? AND length(date_time) < 16",
            (shop_id, d_from, d_to),
        ).fetchone()[0]

        # ---- fill a 7 x 24 table: bills and rupees per weekday and hour ----
        bills_grid = [[0] * 24 for _ in range(7)]
        total_grid = [[0.0] * 24 for _ in range(7)]
        for r in rows:
            wd = (r["dow"] + 6) % 7                      # Sunday 0 -> 6, Monday 1 -> 0
            if 0 <= r["hour"] <= 23:
                bills_grid[wd][r["hour"]] += r["bills"]
                total_grid[wd][r["hour"]] += r["total"]
        open_days_by_wd = [0] * 7
        for r in day_rows:
            open_days_by_wd[(r["dow"] + 6) % 7] = r["n"]

        total_bills = sum(sum(row) for row in bills_grid)
        total_sales = round(sum(sum(row) for row in total_grid), 2)
        open_days = sum(open_days_by_wd)
        hour_bills = [sum(bills_grid[w][h] for w in range(7)) for h in range(24)]
        hour_sales = [round(sum(total_grid[w][h] for w in range(7)), 2) for h in range(24)]

        # ---- is there enough history to give advice? ----
        enough = total_bills >= MIN_BILLS and open_days >= MIN_OPEN_DAYS
        note = None
        if total_bills == 0:
            note = "Not enough data: no bills in this period."
        elif not enough:
            note = ("Not enough data: advice needs at least " + str(MIN_BILLS) + " bills on at least "
                    + str(MIN_OPEN_DAYS) + " different days. This period has " + str(total_bills)
                    + " bills on " + str(open_days) + " days. The numbers are shown, but no advice is given.")

        # ---- the hours from the first to the last hour that had a bill ----
        active = [h for h in range(24) if hour_bills[h] > 0]
        span = list(range(min(active), max(active) + 1)) if active else []

        busy_hours, quiet_hours = [], []
        if enough and span:
            top = max(hour_bills[h] for h in span)
            busy_hours = [h for h in span if hour_bills[h] >= RUSH_SHARE * top]
            low = min(hour_bills[h] for h in span)
            if len(span) >= 3 and low < top:
                quiet_hours = [h for h in span if hour_bills[h] == low]

        hours = []
        for h in span:
            hours.append({
                "hour": h, "label": hour_label(h), "bills": hour_bills[h], "total": hour_sales[h],
                "avg_bills_per_day": round(hour_bills[h] / open_days, 2) if open_days else 0,
                "share_percent": round(hour_bills[h] / total_bills * 100, 1) if total_bills else 0,
                "is_busy": h in busy_hours,
            })

        # ---- per weekday ----
        weekdays = []
        for wd in range(7):
            bills = sum(bills_grid[wd])
            total = round(sum(total_grid[wd]), 2)
            od = open_days_by_wd[wd]
            peak_hour = peak_avg = None
            if enough and od >= 2 and bills >= MIN_WEEKDAY_BILLS:
                ph = max(range(24), key=lambda h: bills_grid[wd][h])
                peak_hour, peak_avg = hour_label(ph), round(bills_grid[wd][ph] / od, 2)
            weekdays.append({
                "weekday": WEEKDAYS[wd], "bills": bills, "total": total, "open_days": od,
                "avg_bills_per_day": round(bills / od, 1) if od else None,
                "avg_sales_per_day": round(total / od, 2) if od else None,
                "peak_hour": peak_hour, "peak_hour_avg_bills": peak_avg,
            })

        busiest_weekday = None
        candidates = [w for w in weekdays if enough and w["open_days"] >= 2]
        if len(candidates) >= 2:
            best = max(candidates, key=lambda w: w["avg_sales_per_day"])
            busiest_weekday = {"weekday": best["weekday"], "avg_sales_per_day": best["avg_sales_per_day"],
                               "avg_bills_per_day": best["avg_bills_per_day"]}

        # ---- plain-words advice, only from the numbers above ----
        advice = []
        if busy_hours:
            advice.append("Busiest time: " + ", ".join(ranges(busy_hours))
                          + ". Keep extra help ready, and pre-pack popular items before these hours.")
        if quiet_hours:
            advice.append("Quietest time: " + ", ".join(ranges(quiet_hours))
                          + ". A good time to restock, count stock or update prices.")
        if busiest_weekday:
            advice.append(busiest_weekday["weekday"] + " is your busiest day (about Rs."
                          + str(busiest_weekday["avg_sales_per_day"]) + " per open day).")
        for w in weekdays:
            if w["peak_hour"]:
                advice.append(w["weekday"] + ": busiest hour is " + w["peak_hour"]
                              + " (about " + str(w["peak_hour_avg_bills"]) + " bills).")

        # ---- heatmap rows: weekday x hour, for a colour table ----
        heatmap = {"hour_labels": [hour_label(h) for h in span],
                   "max_cell": max([bills_grid[w][h] for w in range(7) for h in span] or [0]),
                   "rows": [{"weekday": WEEKDAYS[w], "total_bills": sum(bills_grid[w]),
                             "cells": [{"hour": h, "bills": bills_grid[w][h],
                                        "total": round(total_grid[w][h], 2)} for h in span]}
                            for w in range(7)]}

        return render_template(
            "insights_rush_hours.html",
            summary={"total_bills": total_bills, "total_sales": total_sales, "open_days": open_days,
                     "enough_data": enough},
            hours=hours, weekdays=weekdays, heatmap=heatmap, advice=advice,
            busy_windows=ranges(busy_hours), quiet_windows=ranges(quiet_hours),
            busiest_weekday=busiest_weekday, note=note, bad_time_count=bad_time_count,
            date_from=d_from, date_to=d_to,
        )
