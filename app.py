"""The Pavillion Gardens booking and calendar service.

Run locally with: python app.py
The API intentionally leaves payment-provider initiation as a small integration seam.
"""
from __future__ import annotations

import json
import os
import hmac
import sqlite3
from datetime import date, datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("DATABASE_PATH", str(ROOT / "pavillion.db")))
PORT = int(os.environ.get("PORT", "8000"))
HOST = os.environ.get("HOST", "127.0.0.1")
ADMIN_PASSWORD = os.environ.get("PAVILLION_ADMIN_PASSWORD", "")
SPACE_PRICES = {"Garden Lawn": 1_500_000, "Pavilion Hall": 2_000_000, "Garden + Pavilion": 3_000_000}
SPACES = set(SPACE_PRICES)
PUBLIC_ROOT_FILES = {
    "index.html", "packages.html", "contact.html", "calendar.html",
    "payments.html", "admin.html", "styles.css", "app.js", "favicon.ico",
}


def connect_db():
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connect_db() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS bookings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_date TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            email TEXT NOT NULL,
            phone TEXT NOT NULL,
            event_type TEXT NOT NULL,
            guests INTEGER NOT NULL,
            notes TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'reserved',
            payment_status TEXT NOT NULL DEFAULT 'unpaid',
            created_at TEXT NOT NULL,
            space TEXT NOT NULL DEFAULT 'Garden Lawn',
            amount_ugx INTEGER NOT NULL DEFAULT 0,
            invoice_number TEXT,
            receipt_number TEXT
        )""")
        columns = {row[1] for row in db.execute("PRAGMA table_info(bookings)")}
        for name, declaration in {
            "space": "TEXT NOT NULL DEFAULT 'Garden Lawn'",
            "amount_ugx": "INTEGER NOT NULL DEFAULT 0",
            "invoice_number": "TEXT",
            "receipt_number": "TEXT",
        }.items():
            if name not in columns:
                db.execute(f"ALTER TABLE bookings ADD COLUMN {name} {declaration}")


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def translate_path(self, path):
        requested = unquote(urlparse(path).path)
        if requested in ("", "/"):
            requested = "/index.html"
        relative = requested.lstrip("/")
        candidate = (ROOT / relative).resolve()
        if relative in PUBLIC_ROOT_FILES and candidate.parent == ROOT:
            return str(candidate)
        image_root = (ROOT / "static" / "images").resolve()
        if requested.startswith("/static/images/") and candidate.is_relative_to(image_root):
            return str(candidate)
        return str(ROOT / "__not_public_file__")

    def send_json(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        size = int(self.headers.get("Content-Length", "0"))
        if size > 32_000:
            raise ValueError("Request is too large")
        return json.loads(self.rfile.read(size) or b"{}")

    def is_admin(self):
        supplied = self.headers.get("X-Admin-Password", "")
        return bool(ADMIN_PASSWORD) and hmac.compare_digest(supplied, ADMIN_PASSWORD)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/health":
            return self.send_json({"ok": True})
        if path == "/api/bookings":
            month = parse_qs(urlparse(self.path).query).get("month", [""])[0]
            if len(month) != 7 or month[4:5] != "-":
                return self.send_json({"error": "Use month=YYYY-MM"}, 400)
            with connect_db() as db:
                rows = db.execute("SELECT event_date, event_type, status FROM bookings WHERE event_date LIKE ?", (month + "-%",)).fetchall()
            return self.send_json({"bookings": [dict(row) for row in rows]})
        if path == "/api/admin/bookings":
            if not self.is_admin():
                return self.send_json({"error": "Admin access denied. Configure PAVILLION_ADMIN_PASSWORD and sign in."}, 401)
            month = parse_qs(urlparse(self.path).query).get("month", [""])[0]
            with connect_db() as db:
                if month:
                    rows = db.execute("SELECT * FROM bookings WHERE event_date LIKE ? ORDER BY event_date", (month + "-%",)).fetchall()
                else:
                    rows = db.execute("SELECT * FROM bookings ORDER BY event_date").fetchall()
            return self.send_json({"bookings": [dict(row) for row in rows]})
        if path == "/api/payment":
            booking_id = parse_qs(urlparse(self.path).query).get("booking_id", [""])[0]
            with connect_db() as db:
                row = db.execute("SELECT id, event_date, event_type, guests, status, payment_status FROM bookings WHERE id=?", (booking_id,)).fetchone()
            if not row:
                return self.send_json({"error": "Booking not found"}, 404)
            return self.send_json({"booking": dict(row)})
        return super().do_GET()

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            data = self.read_json()
        except (ValueError, json.JSONDecodeError):
            return self.send_json({"error": "Invalid request body"}, 400)

        if path == "/api/bookings":
            required = ("event_date", "name", "email", "phone", "event_type", "guests")
            if any(not str(data.get(key, "")).strip() for key in required):
                return self.send_json({"error": "Please complete all required fields."}, 400)
            allowed_events = {"Wedding", "Birthday", "Corporate gathering", "Family celebration", "Other"}
            if data["event_type"] not in allowed_events:
                return self.send_json({"error": "Choose a valid event type."}, 400)
            try:
                event_day = date.fromisoformat(str(data["event_date"]))
                guests = int(data["guests"])
                if event_day < date.today() or not 1 <= guests <= 5000:
                    raise ValueError
            except (ValueError, TypeError):
                return self.send_json({"error": "Choose a valid future date and guest count."}, 400)
            try:
                with connect_db() as db:
                    space = str(data.get("space", "Garden Lawn"))
                    if space not in SPACES:
                        return self.send_json({"error": "Choose a valid venue space."}, 400)
                    cur = db.execute("""INSERT INTO bookings(event_date,name,email,phone,event_type,guests,notes,created_at,space,amount_ugx)
                        VALUES(?,?,?,?,?,?,?,?,?,?)""", (event_day.isoformat(), str(data["name"]).strip(), str(data["email"]).strip(),
                        str(data["phone"]).strip(), str(data["event_type"]).strip(), guests, str(data.get("notes", "")).strip(), datetime.utcnow().isoformat(timespec="seconds") + "Z", space, SPACE_PRICES[space]))
                    booking_id = cur.lastrowid
            except sqlite3.IntegrityError:
                return self.send_json({"error": "That date has just been reserved. Please choose another date."}, 409)
            return self.send_json({"id": booking_id, "event_date": event_day.isoformat(), "status": "reserved", "payment_status": "unpaid"}, 201)

        if path == "/api/admin/update":
            if not self.is_admin():
                return self.send_json({"error": "Admin access denied."}, 401)
            try:
                booking_id = int(data.get("booking_id", 0))
                with connect_db() as db:
                    row = db.execute("SELECT id FROM bookings WHERE id=?", (booking_id,)).fetchone()
                    if not row:
                        return self.send_json({"error": "Reservation not found."}, 404)
                    if data.get("action") == "issue_invoice":
                        amount = int(data.get("amount_ugx", 0))
                        if amount < 0:
                            raise ValueError
                        db.execute("UPDATE bookings SET amount_ugx=?, invoice_number=? WHERE id=?", (amount, f"INV-{booking_id:06d}", booking_id))
                    elif data.get("action") == "mark_paid":
                        db.execute("UPDATE bookings SET payment_status='paid', receipt_number=? WHERE id=?", (f"RCP-{booking_id:06d}", booking_id))
                    elif data.get("action") == "cancel":
                        db.execute("UPDATE bookings SET status='cancelled' WHERE id=?", (booking_id,))
                    else:
                        return self.send_json({"error": "Unknown admin action."}, 400)
            except (ValueError, TypeError):
                return self.send_json({"error": "Enter a valid amount in UGX."}, 400)
            return self.send_json({"ok": True})

        if path == "/api/payment":
            # Replace this response with the chosen Tender/payment gateway checkout call.
            booking_id = data.get("booking_id")
            if not booking_id:
                return self.send_json({"error": "A booking ID is required."}, 400)
            with connect_db() as db:
                row = db.execute("SELECT id FROM bookings WHERE id=?", (booking_id,)).fetchone()
            if not row:
                return self.send_json({"error": "Booking not found"}, 404)
            return self.send_json({"message": "Payment provider is ready to be connected. Add your Tender checkout call here.", "booking_id": booking_id, "checkout_url": None}, 501)
        return self.send_json({"error": "Not found"}, 404)


if __name__ == "__main__":
    init_db()
    print(f"The Pavillion Gardens is running on {HOST}:{PORT}")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
