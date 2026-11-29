import os
import traceback

from flask import Flask, jsonify

from db_backup import run_hourly_backup

app = Flask(__name__)


@app.route("/", methods=["POST"])
def scheduled_backup():
    """Private Vercel Schedule target. Reads Neon and sends the backup to ADMIN_ID."""
    try:
        result = run_hourly_backup()
        return jsonify(ok=True, **result), 200
    except Exception:
        traceback.print_exc()
        return jsonify(ok=False, error="Backup failed"), 500
