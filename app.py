# app.py - creates the app and plugs in every module
import os
from flask import Flask, redirect

import helpers, auth, products, customers, billing, reports
import insights, storefront, requests_votes, planner
import assistant, stock_loss, daily_summary, rush_hours, credit_care, combos

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-only-change-me")

helpers.register(app)          # must be first
auth.register(app)
products.register(app)
customers.register(app)
billing.register(app)
reports.register(app)
insights.register(app)
storefront.register(app)
requests_votes.register(app)
planner.register(app)
# ---- extras: put a # in front of a line (and its import above) to switch an extra off ----
assistant.register(app)
stock_loss.register(app)
daily_summary.register(app)
rush_hours.register(app)
credit_care.register(app)
combos.register(app)


@app.route("/")
def home():
    return redirect("/dashboard")      # logged-out users go on to /login


if __name__ == "__main__":
    app.run(debug=True)                # laptop only. Use debug=False for the demo
