# helpers.py - shared tools used by every module
import os
import sqlite3
from datetime import datetime
from functools import wraps

from flask import g, session, redirect, abort

# Full path to inventory.db, next to this file
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "inventory.db")


def get_db():
    # One connection per request, kept in g
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row          # read columns by name
        g.db.execute("PRAGMA foreign_keys = ON")  # SQLite forgets this each time
    return g.db


def close_db(error=None):
    # Runs at the end of every request
    db = g.pop("db", None)
    if db is not None:
        db.close()


def get_shop_id():
    # The shop of the logged-in user. Always use this, never a form value.
    return session.get("shop_id")


def current_user():
    # Small dict for the logged-in user, or None
    if "user_id" not in session:
        return None
    return {
        "id": session["user_id"],
        "name": session.get("name"),
        "role": session.get("role"),
        "shop_id": session.get("shop_id"),
    }


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:      # nobody logged in
            return redirect("/login")
        return view(*args, **kwargs)
    return wrapped


def role_required(*roles):
    # Use like: @role_required("owner")  or  @role_required("owner", "staff")
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if session.get("role") not in roles:
                abort(403)                # forbidden
            return view(*args, **kwargs)
        return wrapped
    return decorator


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M")   # guide's time format


def today_str():
    return datetime.now().strftime("%Y-%m-%d")         # guide's date format


def register(app):
    # Called once from app.py
    app.teardown_appcontext(close_db)

    @app.context_processor
    def inject_user():
        # Makes {{ current_user }} available in every template
        return {"current_user": current_user()}

    @app.errorhandler(403)
    def forbidden(error):
        return "403 - You are not allowed to open this page.", 403
