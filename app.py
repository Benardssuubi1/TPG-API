from __future__ import annotations

import hmac
import json
import os
from datetime import date, datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import psycopg
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parent
DATABASE_URL = os.environ.get("DATABASE_URL", "")
PORT = int(os.environ.get("PORT", "8000"))
ADMIN_PASSWORD = os.environ.get("PAVILLION_ADMIN_PASSWORD", "")
FRONTEND_URL = os.environ.get("FRONTEND_URL", "http://localhost:3000").rstrip("/")

SPACE_PRICES = {
    "Garden Lawn": 750_000,
    "Pavilion Hall": 1_800_000,
    "Garden + Pavilion": 2_500_000,
}
SPACES = set(SPACE_PRICES)


def connect_db():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL environment variable is not set.")
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)


def init_db():
    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS bookings (
                    id SERIAL PRIMARY KEY,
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
                )
            """)
            cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS space TEXT NOT NULL DEFAULT 'Garden Lawn'")
            cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS amount_ugx INTEGER NOT NULL DEFAULT 0")
            cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS invoice_number TEXT")
            cur.execute("ALTER TABLE bookings ADD COLUMN IF NOT EXISTS receipt_number TEXT")
        db.commit()


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def send_cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", FRONTEND_URL)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Admin-Password")

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_cors_headers()
        self.end_headers()

    def send_json(self, payload, status=200):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_cors_headers()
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
                with db.cursor() as cur:
                    cur.execute(
                        "SELECT event_date, event_type, status FROM bookings WHERE event_date LIKE %s",
                        (month + "-%",),
                    )
                    rows = cur.fetchall()
            return self.send_json({"bookings": rows})

        if path == "/api/admin/bookings":
            if not self.is_admin():
                return self.send_json(
                    {"error": "Admin access denied. Configure PAVILLION_ADMIN_PASSWORD and sign in."},
                    401,
                )
            month = parse_qs(urlparse(self.path).query).get("month", [""])[0]
            with connect_db() as db:
                with db.cursor() as cur:
                    if month:
                        cur.execute(
                            "SELECT * FROM bookings WHERE event_date LIKE %s ORDER BY event_date",
                            (month + "-%",),
                        )
                    else:
                        cur.execute("SELECT * FROM bookings ORDER BY event_date")
                    rows = cur.fetchall()
            return self.send_json({"bookings": rows})

        if path == "/api/payment":
            booking_id = parse_qs(urlparse(self.path).query).get("booking_id", [""])[0]
            try:
                booking_id_int = int(booking_id)
            except (ValueError, TypeError):
                return self.send_json({"error": "Invalid booking ID"}, 400)
            with connect_db() as db:
                with db.cursor() as cur:
                    cur.execute(
                        "SELECT id, event_date, event_type, guests, status, payment_status FROM bookings WHERE id = %s",
                        (booking_id_int,),
                    )
                    row = cur.fetchone()
            if not row:
                return self.send_json({"error": "Booking not found"}, 404)
            return self.send_json({"booking": row})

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

            space = str(data.get("space", "Garden Lawn"))
            if space not in SPACES:
                return self.send_json({"error": "Choose a valid venue space."}, 400)

            try:
                with connect_db() as db:
                    with db.cursor() as cur:
                        cur.execute(
                            """
                            INSERT INTO bookings (
                                event_date, name, email, phone, event_type,
                                guests, notes, created_at, space, amount_ugx
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                            RETURNING id
                            """,
                            (
                                event_day.isoformat(),
                                str(data["name"]).strip(),
                                str(data["email"]).strip(),
                                str(data["phone"]).strip(),
                                str(data["event_type"]).strip(),
                                guests,
                                str(data.get("notes", "")).strip(),
                                datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                                space,
                                SPACE_PRICES[space],
                            ),
                        )
                        booking_id = cur.fetchone()["id"]
                    db.commit()
            except UniqueViolation:
                return self.send_json(
                    {"error": "That date has just been reserved. Please choose another date."},
                    409,
                )

            return self.send_json(
                {
                    "id": booking_id,
                    "event_date": event_day.isoformat(),
                    "status": "reserved",
                    "payment_status": "unpaid",
                },
                201,
            )

        if path == "/api/admin/update":
            if not self.is_admin():
                return self.send_json({"error": "Admin access denied."}, 401)
            try:
                booking_id = int(data.get("booking_id", 0))
                with connect_db() as db:
                    with db.cursor() as cur:
                        cur.execute("SELECT id FROM bookings WHERE id = %s", (booking_id,))
                        row = cur.fetchone()
                        if not row:
                            return self.send_json({"error": "Reservation not found."}, 404)

                        action = data.get("action")
                        if action == "issue_invoice":
                            amount = int(data.get("amount_ugx", 0))
                            if amount < 0:
                                raise ValueError
                            cur.execute(
                                "UPDATE bookings SET amount_ugx = %s, invoice_number = %s WHERE id = %s",
                                (amount, f"INV-{booking_id:06d}", booking_id),
                            )
                        elif action == "mark_paid":
                            cur.execute(
                                "UPDATE bookings SET payment_status = 'paid', receipt_number = %s WHERE id = %s",
                                (f"RCP-{booking_id:06d}", booking_id),
                            )
                        elif action == "cancel":
                            cur.execute(
                                "UPDATE bookings SET status = 'cancelled' WHERE id = %s",
                                (booking_id,),
                            )
                        else:
                            return self.send_json({"error": "Unknown admin action."}, 400)
                    db.commit()
            except (ValueError, TypeError):
                return self.send_json({"error": "Enter a valid amount in UGX."}, 400)
            return self.send_json({"ok": True})

        if path == "/api/payment":
            booking_id = data.get("booking_id")
            if not booking_id:
                return self.send_json({"error": "A booking ID is required."}, 400)
            try:
                booking_id_int = int(booking_id)
            except (ValueError, TypeError):
                return self.send_json({"error": "Invalid booking ID."}, 400)

            with connect_db() as db:
                with db.cursor() as cur:
                    cur.execute("SELECT id FROM bookings WHERE id = %s", (booking_id_int,))
                    row = cur.fetchone()
            if not row:
                return self.send_json({"error": "Booking not found"}, 404)
            return self.send_json(
                {
                    "message": "Payment provider is ready to be connected. Add your Tender checkout call here.",
                    "booking_id": booking_id_int,
                    "checkout_url": None,
                },
                501,
            )

        return self.send_json({"error": "Not found"}, 404)


if __name__ == "__main__":
    init_db()
    print(f"The Pavillion Gardens is running on 0.0.0.0:{PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
