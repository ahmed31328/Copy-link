"""
SQLite database initialization, schema, status constants, pricing calculation, and seed data.
"""
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from app.security import hash_password

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "storage" / "copylink.db"
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

ORDER_STATUSES = [
    ("new", "طلب جديد"),
    ("reviewing", "قيد المراجعة"),
    ("awaiting_approval", "بانتظار موافقة العميل"),
    ("approved", "تمت الموافقة"),
    ("printing", "قيد الطباعة"),
    ("ready", "جاهز للاستلام"),
    ("completed", "مكتمل"),
    ("cancelled", "ملغي"),
]

STATUS_LABELS = dict(ORDER_STATUSES)


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def calculate_estimated_price(
    pricing: dict,
    total_pages: int,
    copies: int,
    color_mode: str,
    sides: str,
    paper_size: str,
    finishing: str,
) -> float:
    if color_mode == "color":
        per_page = pricing["color_double_price"] if sides == "double" else pricing["color_single_price"]
    else:
        per_page = pricing["bw_double_price"] if sides == "double" else pricing["bw_single_price"]

    size_mult = pricing["a3_multiplier"] if paper_size == "A3" else 1.0
    pages_cost = total_pages * copies * per_page * size_mult

    finishing_cost = 0.0
    if finishing == "binding":
        finishing_cost = pricing["binding_price"] * copies
    elif finishing == "stapling":
        finishing_cost = pricing["stapling_price"] * copies

    return round(pages_cost + finishing_cost, 2)


def init_db():
    conn = get_connection()
    cur = conn.cursor()

    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('admin', 'shop_owner')),
            full_name TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS shops (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_id INTEGER NOT NULL UNIQUE,
            name TEXT NOT NULL,
            slug TEXT UNIQUE NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            logo_color TEXT NOT NULL DEFAULT '#1E3A8A',
            logo_text TEXT NOT NULL DEFAULT 'CL',
            address TEXT NOT NULL,
            city TEXT NOT NULL DEFAULT 'البصرة',
            latitude REAL NOT NULL DEFAULT 30.5085,
            longitude REAL NOT NULL DEFAULT 47.7804,
            working_hours TEXT NOT NULL DEFAULT '8:00 صباحاً - 9:00 مساءً',
            is_accepting_orders INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'active', 'suspended')),
            qr_token TEXT UNIQUE NOT NULL,
            qr_active INTEGER NOT NULL DEFAULT 1,
            services_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            FOREIGN KEY (owner_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS shop_pricing (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL UNIQUE,
            bw_single_price REAL NOT NULL DEFAULT 50,
            bw_double_price REAL NOT NULL DEFAULT 75,
            color_single_price REAL NOT NULL DEFAULT 250,
            color_double_price REAL NOT NULL DEFAULT 400,
            a3_multiplier REAL NOT NULL DEFAULT 2.0,
            binding_price REAL NOT NULL DEFAULT 1500,
            stapling_price REAL NOT NULL DEFAULT 250,
            currency TEXT NOT NULL DEFAULT 'د.ع',
            updated_at TEXT NOT NULL,
            FOREIGN KEY (shop_id) REFERENCES shops(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_number TEXT UNIQUE NOT NULL,
            secret_code TEXT NOT NULL,
            shop_id INTEGER NOT NULL,
            customer_alias TEXT NOT NULL DEFAULT 'عميل',
            status TEXT NOT NULL DEFAULT 'new',
            copies INTEGER NOT NULL DEFAULT 1,
            color_mode TEXT NOT NULL DEFAULT 'bw',
            sides TEXT NOT NULL DEFAULT 'single',
            paper_size TEXT NOT NULL DEFAULT 'A4',
            finishing TEXT NOT NULL DEFAULT 'none',
            notes TEXT NOT NULL DEFAULT '',
            total_pages INTEGER NOT NULL DEFAULT 1,
            estimated_price REAL NOT NULL DEFAULT 0,
            final_price REAL,
            is_custom_quote INTEGER NOT NULL DEFAULT 0,
            estimated_completion_time TEXT NOT NULL DEFAULT '',
            files_deleted_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (shop_id) REFERENCES shops(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS order_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            shop_id INTEGER NOT NULL,
            original_filename TEXT NOT NULL,
            stored_filename TEXT NOT NULL,
            mime_type TEXT NOT NULL,
            file_size INTEGER NOT NULL,
            page_count INTEGER NOT NULL DEFAULT 1,
            is_deleted INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
            FOREIGN KEY (shop_id) REFERENCES shops(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS order_status_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            status TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            actor_role TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS order_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            sender_role TEXT NOT NULL CHECK(sender_role IN ('customer', 'shop_owner')),
            message_type TEXT NOT NULL DEFAULT 'text' CHECK(message_type IN ('text', 'price_quote', 'status_update')),
            content TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS complaints (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_number TEXT NOT NULL DEFAULT '',
            shop_id INTEGER,
            subject TEXT NOT NULL,
            details TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open', 'in_review', 'resolved')),
            admin_note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            FOREIGN KEY (shop_id) REFERENCES shops(id) ON DELETE SET NULL
        );
        """
    )
    conn.commit()

    # Seed default Admin and 3 demo shops if empty
    existing_admin = cur.execute("SELECT id FROM users WHERE role = 'admin'").fetchone()
    if not existing_admin:
        ts = now_iso()
        cur.execute(
            "INSERT INTO users (email, password_hash, role, full_name, created_at) VALUES (?, ?, 'admin', ?, ?)",
            ("admin@copylink.iq", hash_password("Admin@2026"), "مدير منصة CopyLink", ts),
        )

        demo_shops = [
            {
                "email": "andalus@copylink.iq",
                "password": "Shop@2026",
                "owner_name": "أحمد العلي",
                "name": "مكتبة ومطبعة الأندلس الذكية",
                "slug": "andalus-print",
                "description": "استنساخ الملازم الدراسية، طباعة البحوث الجامعية، التجليد الحلزوني والحراري بجودة عالية.",
                "logo_color": "#1E3A8A",
                "logo_text": "أندلس",
                "address": "العشار - شارع الاستقلال، قرب كلية الآداب",
                "city": "البصرة",
                "lat": 30.5112,
                "lng": 47.8135,
                "hours": "8:00 صباحاً - 10:00 مساءً",
                "qr_token": "qr-andalus-basrah-01",
                "services": {"bw": True, "color": True, "double_sided": True, "a4": True, "a3": True, "binding": True, "stapling": True},
                "pricing": (50, 75, 250, 400, 2.0, 1500, 250),
            },
            {
                "email": "university@copylink.iq",
                "password": "Shop@2026",
                "owner_name": "سارة الحسيني",
                "name": "مركز الجامعة الرقمي للطباعة",
                "slug": "university-digital",
                "description": "متخصصون في طباعة مشاريع التخرج، المخططات الهندسية A3، وملفات PDF بسرعة فائقة.",
                "logo_color": "#0284C7",
                "logo_text": "جامعة",
                "address": "كرمة علي - مقابل بوابة جامعة البصرة",
                "city": "البصرة",
                "lat": 30.5675,
                "lng": 47.7490,
                "hours": "7:30 صباحاً - 8:00 مساءً",
                "qr_token": "qr-univ-basrah-02",
                "services": {"bw": True, "color": True, "double_sided": True, "a4": True, "a3": True, "binding": True, "stapling": True},
                "pricing": (40, 65, 200, 350, 2.0, 1250, 200),
            },
            {
                "email": "noor@copylink.iq",
                "password": "Shop@2026",
                "owner_name": "مصطفى الكاظمي",
                "name": "مطبعة النور السريعة",
                "slug": "noor-express",
                "description": "طباعة المستندات الرسمية وأوراق المعاملات والصور الملونة بدقة احترافية.",
                "logo_color": "#0F172A",
                "logo_text": "نور",
                "address": "الجزائر - تقاطع الطويسة، بناية النور",
                "city": "البصرة",
                "lat": 30.5018,
                "lng": 47.8260,
                "hours": "9:00 صباحاً - 9:00 مساءً",
                "qr_token": "qr-noor-basrah-03",
                "services": {"bw": True, "color": True, "double_sided": True, "a4": True, "a3": False, "binding": True, "stapling": True},
                "pricing": (50, 80, 300, 500, 2.0, 2000, 250),
            },
        ]

        for s in demo_shops:
            cur.execute(
                "INSERT INTO users (email, password_hash, role, full_name, created_at) VALUES (?, ?, 'shop_owner', ?, ?)",
                (s["email"], hash_password(s["password"]), s["owner_name"], ts),
            )
            owner_id = cur.lastrowid
            cur.execute(
                """
                INSERT INTO shops (owner_id, name, slug, description, logo_color, logo_text, address, city,
                                   latitude, longitude, working_hours, is_accepting_orders, status, qr_token, qr_active, services_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'active', ?, 1, ?, ?)
                """,
                (
                    owner_id, s["name"], s["slug"], s["description"], s["logo_color"], s["logo_text"],
                    s["address"], s["city"], s["lat"], s["lng"], s["hours"], s["qr_token"],
                    json.dumps(s["services"], ensure_ascii=False), ts
                ),
            )
            shop_id = cur.lastrowid
            p = s["pricing"]
            cur.execute(
                """
                INSERT INTO shop_pricing (shop_id, bw_single_price, bw_double_price, color_single_price, color_double_price,
                                          a3_multiplier, binding_price, stapling_price, currency, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'د.ع', ?)
                """,
                (shop_id, p[0], p[1], p[2], p[3], p[4], p[5], p[6], ts),
            )

        conn.commit()
    conn.close()
