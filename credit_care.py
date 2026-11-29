# credit_care.py - Credit Care: payment habits, risk level, suggested limit, reminders (owner only)
import re
from datetime import datetime, timedelta
from urllib.parse import quote

from flask import render_template, request, flash

from helpers import get_db, get_shop_id, login_required, role_required
from products import to_int
from customers import get_customer
from insights import to_date

# ---- OUR OWN RULES, in one place. Change a number here and the page follows ----
OVERDUE_DAYS = 30        # an unpaid credit older than this is overdue
HIGH_DAYS = 60           # ...older than this is a strong warning
MIN_CREDITS = 2          # least credit entries before we rate a customer
SILENT_DAYS = 60         # no payment for this long while credit is pending
LOW_PAID_RATIO = 0.5     # paid back less than half of all credit given
HOLIDAY_DAYS = 5         # same window as /dues


def money(x):
    return "%.2f" % x


def whatsapp_number(phone):
    # 10 digits get 91 in front. None if the number is not usable.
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


def analyse(entries, today):
    # entries = one customer's credit_entries, oldest first. Returns the facts.
    # Payments are matched to the OLDEST unpaid credit first (FIFO).
    credits, cleared_peaks = [], []
    total_credit = total_paid = 0.0
    credit_count = payment_count = 0
    last_payment = None
    running = peak = 0.0
    for e in entries:
        amount = float(e["amount"])
        when = to_date(e["date"])
        if e["type"] == "credit":
            credit_count += 1
            total_credit += amount
            credits.append({"date": e["date"], "when": when, "amount": round(amount, 2),
                            "remaining": round(amount, 2), "cleared_on": None, "days_to_pay": None})
            running = round(running + amount, 2)
            peak = max(peak, running)
        else:
            payment_count += 1
            total_paid += amount
            last_payment = e["date"]
            left = amount
            for c in credits:                          # pay the oldest credit first
                if left <= 0.004:
                    break
                if c["remaining"] <= 0.004:
                    continue
                used = min(left, c["remaining"])
                c["remaining"] = round(c["remaining"] - used, 2)
                left = round(left - used, 2)
                if c["remaining"] <= 0.004:            # this credit is now fully paid
                    c["remaining"] = 0.0
                    c["cleared_on"] = e["date"]
                    if c["when"] and when:
                        c["days_to_pay"] = max((when - c["when"]).days, 0)
            running = round(running - amount, 2)
            if running <= 0.004:                       # balance back to zero: a cleared stretch
                running = 0.0
                if peak > 0:
                    cleared_peaks.append(peak)         # the most owed in that stretch
                peak = 0.0

    unpaid = [c for c in credits if c["remaining"] > 0.004]
    oldest = unpaid[0] if unpaid else None
    oldest_days = (today - oldest["when"]).days if oldest and oldest["when"] else None
    overdue_amount = round(sum(c["remaining"] for c in unpaid
                               if c["when"] and (today - c["when"]).days > OVERDUE_DAYS), 2)
    cleared_days = [c["days_to_pay"] for c in credits if c["days_to_pay"] is not None]
    last_when = to_date(last_payment)
    since_payment = (today - last_when).days if last_when else None
    return {
        "credit_count": credit_count, "payment_count": payment_count,
        "total_credit": round(total_credit, 2), "total_paid": round(total_paid, 2),
        "balance": round(total_credit - total_paid, 2),
        "paid_ratio": round(total_paid / total_credit, 2) if total_credit > 0 else None,
        "oldest_unpaid_date": oldest["date"] if oldest else None,
        "oldest_unpaid_days": oldest_days, "overdue_amount": overdue_amount,
        "cleared_count": len(cleared_days),
        "avg_days_to_pay": round(sum(cleared_days) / len(cleared_days), 1) if cleared_days else None,
        "last_payment_date": last_payment, "days_since_last_payment": since_payment,
        "peak_cleared": max(cleared_peaks) if cleared_peaks else None,
        "credits": credits,
    }


def rate(m):
    # Returns (score, level, reasons). A rule-based score from this customer's OWN history.
    if m["credit_count"] < MIN_CREDITS:
        return None, "not_rated", ["Not enough history: " + str(m["credit_count"])
                                   + " credit entry so far, at least " + str(MIN_CREDITS)
                                   + " are needed to rate a customer."]
    points, reasons = 0, []
    owing = m["balance"] > 0
    od = m["oldest_unpaid_days"]
    if owing and od is not None:
        if od > HIGH_DAYS:
            points += 60
            reasons.append("Oldest unpaid credit is " + str(od) + " days old (more than "
                           + str(HIGH_DAYS) + ").")
        elif od > OVERDUE_DAYS:
            points += 30
            reasons.append("Oldest unpaid credit is " + str(od) + " days old (more than "
                           + str(OVERDUE_DAYS) + ").")
    if m["avg_days_to_pay"] is not None and m["avg_days_to_pay"] > OVERDUE_DAYS:
        points += 20
        reasons.append("Takes about " + str(m["avg_days_to_pay"]) + " days on average to repay a credit.")
    if owing and m["paid_ratio"] is not None and m["paid_ratio"] < LOW_PAID_RATIO:
        points += 10
        reasons.append("Has repaid only " + str(round(m["paid_ratio"] * 100)) + "% of all credit given.")
    quiet = m["days_since_last_payment"] if m["days_since_last_payment"] is not None else od
    if owing and quiet is not None and quiet > SILENT_DAYS:
        points += 10
        reasons.append("No payment for " + str(quiet) + " days while credit is pending.")
    points = min(points, 100)
    if not reasons:
        reasons.append("No warning signs in this customer's payment history.")
    level = "high" if points >= 60 else "medium" if points >= 20 else "low"
    return points, level, reasons


def suggest_limit(level, m):
    # Returns (limit, room_left, text). A suggestion only. The app does not block credit.
    if level == "not_rated":
        return None, None, "Not enough history to suggest a limit."
    if level == "high":
        return None, None, "Do not give more credit until the overdue amount is paid."
    if m["peak_cleared"] is None:
        return None, None, "No credit has been fully repaid yet, so no limit is suggested."
    limit = int(round(m["peak_cleared"]))
    room = max(round(limit - m["balance"], 2), 0)
    text = "Suggested limit Rs." + str(limit) + ": the most this customer has owed and then repaid in full."
    if level == "medium":
        text += " Give credit carefully and ask for a payment first."
    return limit, room, text


def build_message(shop_name, name, balance, oldest_date, holiday):
    text = ("Hello " + name + ", a gentle reminder from " + shop_name
            + ". Your credit balance with us is Rs." + money(balance))
    if oldest_date:
        text += " (pending since " + oldest_date + ")"
    text += "."
    if holiday:
        text += " If you can, please pay before " + holiday["name"] + " (" + holiday["date"] + ")."
    return text + " Thank you!"


def register(app):

    # ---------- /credit/care ----------
    @app.route("/credit/care")
    @login_required
    @role_required("owner")
    def credit_care():
        db = get_db()
        shop_id = get_shop_id()
        today = datetime.now().date()
        today_text = today.strftime("%Y-%m-%d")
        limit_text = (today + timedelta(days=HOLIDAY_DAYS)).strftime("%Y-%m-%d")

        shop = db.execute("SELECT name FROM shops WHERE id = ?", (shop_id,)).fetchone()
        # holidays is shared by all shops (no shop_id). Empty table: nobody is tagged.
        hol = db.execute(
            "SELECT date, name, kind FROM holidays WHERE date >= ? AND date <= ? ORDER BY date LIMIT 1",
            (today_text, limit_text),
        ).fetchone()
        holiday = dict(hol) if hol else None

        # One query: every credit entry of this shop, grouped per customer in Python
        rows = db.execute(
            "SELECT c.id AS customer_id, c.name, c.phone, e.type, e.amount, e.date "
            "FROM customers c JOIN credit_entries e "
            "ON e.customer_id = c.id AND e.shop_id = c.shop_id "
            "WHERE c.shop_id = ? ORDER BY c.id, e.date, e.id",
            (shop_id,),
        ).fetchall()
        people = {}
        for r in rows:
            p = people.setdefault(r["customer_id"], {"name": r["name"], "phone": r["phone"], "entries": []})
            p["entries"].append(r)

        customers, summary = [], {"customers": 0, "with_dues": 0, "pending_total": 0.0,
                                  "overdue_total": 0.0, "high": 0, "medium": 0,
                                  "not_rated": 0, "collect_now": 0}
        for cid, p in people.items():
            m = analyse(p["entries"], today)
            score, level, reasons = rate(m)
            limit, room, limit_text_ = suggest_limit(level, m)
            owing = m["balance"] > 0
            message_text = whatsapp_url = whatsapp_note = None
            if owing:
                message_text = build_message(shop["name"], p["name"], m["balance"],
                                             m["oldest_unpaid_date"], holiday)
                number = whatsapp_number(p["phone"])
                if number:
                    whatsapp_url = "https://wa.me/" + number + "?text=" + quote(message_text, safe="")
                else:
                    whatsapp_note = "No usable phone number saved. Copy the message and send it yourself."
            item = {k: v for k, v in m.items() if k not in ("credits", "peak_cleared")}
            item.update({
                "id": cid, "name": p["name"], "phone": p["phone"],
                "risk_score": score, "risk_level": level, "risk_reasons": reasons,
                "suggested_limit": limit, "room_left": room, "limit_advice": limit_text_,
                "collect_now": bool(owing and holiday),
                "collect_reason": ("Collect before " + holiday["name"] + " on " + holiday["date"])
                                  if (owing and holiday) else None,
                "message_text": message_text, "whatsapp_url": whatsapp_url,
                "whatsapp_note": whatsapp_note,
            })
            customers.append(item)
            summary["customers"] += 1
            if owing:
                summary["with_dues"] += 1
                summary["pending_total"] += m["balance"]
                summary["overdue_total"] += m["overdue_amount"]
                if holiday:
                    summary["collect_now"] += 1
            if level in ("high", "medium", "not_rated"):
                summary[level] += 1
        summary["pending_total"] = round(summary["pending_total"], 2)
        summary["overdue_total"] = round(summary["overdue_total"], 2)

        # customers who owe come first, then the highest risk score, then the biggest balance
        customers.sort(key=lambda x: (x["balance"] <= 0,
                                      -(x["risk_score"] if x["risk_score"] is not None else -1),
                                      -x["balance"]))
        note = None if customers else "Not enough data: no credit entries yet."

        # ---- optional detail of ONE customer: ?customer_id= ----
        detail = None
        wanted = to_int(request.args.get("customer_id"))
        if request.args.get("customer_id") is not None:
            cust = get_customer(db, shop_id, wanted) if wanted is not None else None
            if cust is None:
                flash("Customer not found.", "error")
            else:
                entries = people.get(cust["id"], {}).get("entries", [])
                m = analyse(entries, today)
                ledger = db.execute(
                    "SELECT e.date, e.type, e.amount, s.bill_no FROM credit_entries e "
                    "LEFT JOIN sales s ON s.id = e.sale_id "
                    "WHERE e.shop_id = ? AND e.customer_id = ? ORDER BY e.id DESC LIMIT 100",
                    (shop_id, cust["id"]),
                ).fetchall()
                detail = {"id": cust["id"], "name": cust["name"], "phone": cust["phone"],
                          "credits": [{k: v for k, v in c.items() if k != "when"} for c in m["credits"]],
                          "ledger": [dict(r) for r in ledger]}

        return render_template(
            "credit_care.html", customers=customers, summary=summary, holiday=holiday,
            note=note, detail=detail,
            rules={"overdue_days": OVERDUE_DAYS, "high_days": HIGH_DAYS, "min_credits": MIN_CREDITS,
                   "silent_days": SILENT_DAYS, "low_paid_percent": int(LOW_PAID_RATIO * 100)},
        )
