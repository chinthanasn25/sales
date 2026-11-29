# requests_votes.py - item requests, votes, owner decisions, demand helper
import sqlite3

from flask import render_template, request, redirect, flash, session, abort

from helpers import get_db, get_shop_id, login_required, role_required, now_str
from products import to_int
from storefront import begin_write            # same "take the write lock first" helper

ALL_STATUSES = ("open", "accepted", "rejected", "stocked")
VOTE_STATUSES = ("open", "accepted")          # votes are allowed only while the request is alive
# The only allowed moves. "stocked" is possible only after "accepted".
NEXT_STATUS = {
    "open": ("accepted", "rejected"),
    "accepted": ("stocked", "rejected"),
}
MAX_NAME = 60
MAX_NOTE = 200
MAX_QTY = 10000


class RequestError(Exception):
    # Our own error type: the message is safe to show to the user
    pass


# ---------- small helper functions ----------

def clean_name(text):
    # "  banana    leaf " -> "banana leaf" (keeps the capital letters for display)
    return " ".join((text or "").split())


def name_key(text):
    # The comparison form: no extra spaces, all lower case. "Banana  LEAF" -> "banana leaf"
    return clean_name(text).lower()


def public_shop(db, shop_id):
    # The shop only if it is public. Customers can see only public shops.
    return db.execute(
        "SELECT id, name, address, area_type, phone, open_time, close_time "
        "FROM shops WHERE id = ? AND is_public = 1",
        (shop_id,),
    ).fetchone()


def request_demand(db, shop_id):
    # For the planner. Accepted requests that are not stocked yet, with the total quantity
    # voters want. It never reads the session, so any module can call it.
    # Returns [] when there is nothing. Nothing is invented.
    rows = db.execute(
        "SELECT r.id AS request_id, r.item_name, COUNT(v.id) AS votes, "
        "ROUND(COALESCE(SUM(v.qty_wanted), 0), 2) AS total_qty "
        "FROM item_requests r "
        "LEFT JOIN request_votes v ON v.request_id = r.id AND v.shop_id = r.shop_id "
        "WHERE r.shop_id = ? AND r.status = 'accepted' "
        "GROUP BY r.id ORDER BY total_qty DESC, r.item_name",
        (shop_id,),
    ).fetchall()
    return [{"request_id": r["request_id"], "item_name": r["item_name"],
             "name_key": name_key(r["item_name"]),       # for matching with products.name
             "votes": r["votes"], "total_qty": r["total_qty"]} for r in rows]


def register(app):

    # ---------- /requests (list, and add a request) ----------
    @app.route("/requests", methods=["GET", "POST"])
    @login_required
    def item_requests():
        db = get_db()
        user_id = session["user_id"]
        is_customer = session.get("role") == "customer"

        if request.method == "POST":
            if not is_customer:
                abort(403)                         # only customers add requests
            shop_id = to_int(request.values.get("shop_id"))   # hidden field or ?shop_id=
            back = "/requests?shop_id=" + str(shop_id) if shop_id is not None else "/shops"
            item_name = clean_name(request.form.get("item_name"))
            note = request.form.get("note", "").strip() or None
            try:
                if shop_id is None:
                    raise RequestError("Shop not found.")
                if not item_name:
                    raise RequestError("Item name is required.")
                if len(item_name) > MAX_NAME:
                    raise RequestError("Item name is too long (" + str(MAX_NAME) + " characters at most).")
                if note and len(note) > MAX_NOTE:
                    raise RequestError("The note is too long (" + str(MAX_NOTE) + " characters at most).")

                begin_write(db)                    # lock first, so two same requests take turns
                if public_shop(db, shop_id) is None:
                    raise RequestError("Shop not found.")

                # Same name (ignoring case and extra spaces) already open or accepted?
                live = db.execute(
                    "SELECT id, item_name FROM item_requests "
                    "WHERE shop_id = ? AND status IN ('open', 'accepted')",
                    (shop_id,),
                ).fetchall()
                for r in live:
                    if name_key(r["item_name"]) == name_key(item_name):
                        db.rollback()              # nothing was written: just end the transaction
                        flash("'" + r["item_name"] + "' was already requested. "
                              "Vote on it instead of adding it again.", "info")
                        return redirect(back + "#request-" + str(r["id"]))

                db.execute(
                    "INSERT INTO item_requests (shop_id, requested_by, item_name, note, status, created_at) "
                    "VALUES (?, ?, ?, ?, 'open', ?)",
                    (shop_id, user_id, item_name, note, now_str()),
                )
                db.commit()
            except RequestError as e:
                db.rollback()
                flash(str(e), "error")
                return redirect(back)
            except sqlite3.Error:
                db.rollback()
                flash("Could not save the request. Nothing was changed.", "error")
                return redirect(back)

            flash("Request added. Other customers can now vote on it.", "success")
            return redirect(back)

        # ---- GET ----
        shop_id = to_int(request.args.get("shop_id"))
        shop = public_shop(db, shop_id) if shop_id is not None else None
        if shop is None:
            flash("Choose a shop first.", "error")
            return redirect("/shops")

        rows = db.execute(
            "SELECT r.id, r.item_name, r.note, r.status, r.created_at, "
            "(r.requested_by = ?) AS is_mine, "
            "COUNT(v.id) AS vote_count, "
            "ROUND(COALESCE(SUM(v.qty_wanted), 0), 2) AS total_qty, "
            "(SELECT qty_wanted FROM request_votes "
            " WHERE request_id = r.id AND user_id = ?) AS my_qty "
            "FROM item_requests r "
            "LEFT JOIN request_votes v ON v.request_id = r.id AND v.shop_id = r.shop_id "
            "WHERE r.shop_id = ? "
            "GROUP BY r.id ORDER BY vote_count DESC, total_qty DESC, r.id DESC LIMIT 100",
            (user_id, user_id, shop_id),
        ).fetchall()

        requests_list = []
        for r in rows:
            item = dict(r)
            item["is_mine"] = bool(r["is_mine"])
            item["can_vote"] = is_customer and r["status"] in VOTE_STATUSES
            requests_list.append(item)

        return render_template("requests.html", shop=shop, requests=requests_list,
                               can_request=is_customer, max_name=MAX_NAME, max_note=MAX_NOTE)

    # ---------- /requests/<id>/vote ----------
    @app.route("/requests/<int:request_id>/vote", methods=["POST"])
    @login_required
    @role_required("customer")
    def request_vote(request_id):
        db = get_db()
        user_id = session["user_id"]
        back = "/shops"
        try:
            qty = to_int(request.form.get("qty_wanted"))       # whole numbers only
            if qty is None or qty <= 0:
                raise RequestError("Quantity must be a whole number above 0.")
            if qty > MAX_QTY:
                raise RequestError("Quantity is too large.")

            begin_write(db)
            # The request must exist AND belong to a public shop
            req = db.execute(
                "SELECT r.id, r.shop_id, r.item_name, r.status FROM item_requests r "
                "JOIN shops s ON s.id = r.shop_id WHERE r.id = ? AND s.is_public = 1",
                (request_id,),
            ).fetchone()
            # If the page also sent shop_id, it must be the request's own shop
            sent_shop = request.form.get("shop_id", "").strip()
            if req is None or (sent_shop and to_int(sent_shop) != req["shop_id"]):
                raise RequestError("Request not found.")
            back = "/requests?shop_id=" + str(req["shop_id"])

            if req["status"] not in VOTE_STATUSES:
                raise RequestError("Voting is closed for this request.")

            mine = db.execute(
                "SELECT id FROM request_votes WHERE request_id = ? AND user_id = ?",
                (request_id, user_id),
            ).fetchone()
            if mine:                                            # already voted: change the vote
                db.execute(
                    "UPDATE request_votes SET qty_wanted = ?, created_at = ? "
                    "WHERE id = ? AND shop_id = ?",
                    (qty, now_str(), mine["id"], req["shop_id"]),
                )
                message = "Your vote is updated: " + str(qty) + "."
            else:
                db.execute(
                    "INSERT INTO request_votes (shop_id, request_id, user_id, qty_wanted, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (req["shop_id"], request_id, user_id, qty, now_str()),
                )
                message = "Vote saved: you would buy " + str(qty) + "."
            db.commit()
        except RequestError as e:
            db.rollback()
            flash(str(e), "error")
            return redirect(back)
        except sqlite3.Error:
            db.rollback()
            flash("Could not save your vote. Nothing was changed.", "error")
            return redirect(back)

        flash(message, "success")
        return redirect(back + "#request-" + str(request_id))

    # ---------- /shop/requests ----------
    @app.route("/shop/requests")
    @login_required
    @role_required("owner", "staff")
    def shop_requests():
        db = get_db()
        shop_id = get_shop_id()
        status = request.args.get("status", "").strip()
        if status not in ALL_STATUSES:
            status = ""

        sql = ("SELECT r.id, r.item_name, r.note, r.status, r.created_at, "
               "u.name AS requested_by_name, COUNT(v.id) AS vote_count, "
               "ROUND(COALESCE(SUM(v.qty_wanted), 0), 2) AS total_qty "
               "FROM item_requests r JOIN users u ON u.id = r.requested_by "
               "LEFT JOIN request_votes v ON v.request_id = r.id AND v.shop_id = r.shop_id "
               "WHERE r.shop_id = ?")
        params = [shop_id]
        if status:
            sql += " AND r.status = ?"
            params.append(status)
        # live requests first, then most votes, then most quantity
        sql += (" GROUP BY r.id ORDER BY (r.status IN ('rejected', 'stocked')), "
                "vote_count DESC, total_qty DESC, r.id LIMIT 200")
        rows = db.execute(sql, params).fetchall()

        requests_list = []
        for r in rows:
            item = dict(r)
            item["allowed_next"] = list(NEXT_STATUS.get(r["status"], ()))
            requests_list.append(item)

        counts = {s: 0 for s in ALL_STATUSES}
        for r in db.execute(
            "SELECT status, COUNT(*) AS n FROM item_requests WHERE shop_id = ? GROUP BY status",
            (shop_id,),
        ).fetchall():
            counts[r["status"]] = r["n"]

        return render_template("shop_requests.html", requests=requests_list, status=status,
                               statuses=ALL_STATUSES, status_counts=counts)

    # ---------- /shop/requests/<id>/decision ----------
    @app.route("/shop/requests/<int:request_id>/decision", methods=["POST"])
    @login_required
    @role_required("owner", "staff")
    def shop_request_decision(request_id):
        db = get_db()
        shop_id = get_shop_id()
        new_status = request.form.get("status", "").strip()
        try:
            if new_status not in ("accepted", "rejected", "stocked"):
                raise RequestError("Choose accepted, rejected or stocked.")

            begin_write(db)
            req = db.execute(
                "SELECT id, item_name, status FROM item_requests WHERE id = ? AND shop_id = ?",
                (request_id, shop_id),
            ).fetchone()
            if req is None:
                raise RequestError("Request not found.")
            if new_status not in NEXT_STATUS.get(req["status"], ()):
                raise RequestError("A request that is '" + req["status"]
                                   + "' cannot be changed to '" + new_status + "'."
                                   + (" Accept it first." if new_status == "stocked" else ""))

            cur = db.execute(
                "UPDATE item_requests SET status = ? WHERE id = ? AND shop_id = ? AND status = ?",
                (new_status, request_id, shop_id, req["status"]),
            )
            if cur.rowcount != 1:
                raise RequestError("The request was changed by someone else. Please check it again.")
            db.commit()
        except RequestError as e:
            db.rollback()
            flash(str(e), "error")
            return redirect("/shop/requests")
        except sqlite3.Error:
            db.rollback()
            flash("Could not save. Nothing was changed.", "error")
            return redirect("/shop/requests")

        if new_status == "stocked":
            flash("'" + req["item_name"] + "' marked stocked. Add it in Products and Stock in "
                  "so customers can order it.", "success")
        else:
            flash("'" + req["item_name"] + "' marked " + new_status + ".", "success")
        return redirect("/shop/requests")
