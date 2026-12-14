"""
CopyLink — منصة الاستنساخ والطباعة الذكية
Main FastAPI application serving HTML pages, REST APIs, secure file endpoints, QR codes, and SSE streams.
"""
import asyncio
import json
import math
import re
from pathlib import Path
from typing import List, Optional

from fastapi import (
    Cookie,
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from app.database import (
    ORDER_STATUSES,
    STATUS_LABELS,
    calculate_estimated_price,
    get_connection,
    init_db,
    now_iso,
)
from app.file_utils import (
    cleanup_expired_order_files,
    get_file_path,
    is_allowed_file,
    save_uploaded_file,
)
from app.qr_generator import generate_qr_png_bytes, generate_qr_svg
from app.security import (
    create_file_token,
    create_session_token,
    generate_order_number,
    generate_qr_token,
    generate_secret_code,
    hash_password,
    rate_limiter,
    verify_file_token,
    verify_password,
    verify_session_token,
)
from app.sse import sse_hub

BASE_DIR = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

app = FastAPI(title="CopyLink - منصة الاستنساخ والطباعة الذكية")
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

SESSION_COOKIE_NAME = "copylink_session"


@app.on_event("startup")
def on_startup():
    init_db()


# ---------------------------------------------------------------------------
# Helpers & Auth Dependencies
# ---------------------------------------------------------------------------

def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return round(2 * r * math.asin(math.sqrt(a)), 2)


def get_current_session(copylink_session: Optional[str] = Cookie(default=None)) -> Optional[dict]:
    if not copylink_session:
        return None
    return verify_session_token(copylink_session)


def require_shop_owner(session: Optional[dict] = Depends(get_current_session)) -> dict:
    if not session or session.get("role") != "shop_owner" or not session.get("sid"):
        raise HTTPException(status_code=401, detail="يرجى تسجيل الدخول كصاحب محل")
    return session


def require_admin(session: Optional[dict] = Depends(get_current_session)) -> dict:
    if not session or session.get("role") != "admin":
        raise HTTPException(status_code=401, detail="صلاحيات مدير المنصة مطلوبة")
    return session


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def row_to_dict(row) -> dict:
    return dict(row) if row is not None else {}


# ---------------------------------------------------------------------------
# HTML Page Routes
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def page_index(request: Request):
    return templates.TemplateResponse(request=request, name="index.html", context={"request": request})


@app.get("/s/{qr_token}", response_class=HTMLResponse)
def page_shop_qr_order(request: Request, qr_token: str):
    conn = get_connection()
    shop = conn.execute(
        """
        SELECT s.*, p.bw_single_price, p.bw_double_price, p.color_single_price,
               p.color_double_price, p.a3_multiplier, p.binding_price, p.stapling_price, p.currency
        FROM shops s
        JOIN shop_pricing p ON p.shop_id = s.id
        WHERE s.qr_token = ?
        """,
        (qr_token,),
    ).fetchone()
    conn.close()

    if not shop:
        return templates.TemplateResponse(request=request, name="shop_order.html", context={"request": request, "error": "رمز QR غير صالح أو المحل غير موجود.", "shop": None},
            status_code=404,
        )
    if not shop["qr_active"]:
        return templates.TemplateResponse(request=request, name="shop_order.html", context={"request": request, "error": "تم إيقاف رابط QR الخاص بهذا المحل مؤقتاً من قبل الإدارة.", "shop": None}, status_code=403)
    if shop["status"] != "active":
        return templates.TemplateResponse(request=request, name="shop_order.html", context={"request": request, "error": "هذا المحل غير مفعل حالياً لاستقبال الطلبات.", "shop": None}, status_code=403)

    shop_dict = dict(shop)
    shop_dict["services"] = json.loads(shop_dict.get("services_json") or "{}")
    return templates.TemplateResponse(request=request, name="shop_order.html", context={"request": request, "shop": shop_dict, "error": None})


@app.get("/track", response_class=HTMLResponse)
def page_track(request: Request):
    return templates.TemplateResponse(request=request, name="track.html", context={"request": request, "statuses": ORDER_STATUSES})


@app.get("/shops", response_class=HTMLResponse)
def page_shops(request: Request):
    return templates.TemplateResponse(request=request, name="shops.html", context={"request": request})


@app.get("/shop/login", response_class=HTMLResponse)
def page_shop_login(request: Request, session: Optional[dict] = Depends(get_current_session)):
    if session and session.get("role") == "shop_owner":
        return RedirectResponse(url="/shop/dashboard", status_code=302)
    return templates.TemplateResponse(request=request, name="shop_login.html", context={"request": request})


@app.get("/shop/dashboard", response_class=HTMLResponse)
def page_shop_dashboard(request: Request, session: Optional[dict] = Depends(get_current_session)):
    if not session or session.get("role") != "shop_owner":
        return RedirectResponse(url="/shop/login", status_code=302)
    return templates.TemplateResponse(request=request, name="shop_dashboard.html", context={"request": request, "statuses": ORDER_STATUSES})


@app.get("/admin", response_class=HTMLResponse)
def page_admin(request: Request):
    return templates.TemplateResponse(request=request, name="admin.html", context={"request": request, "statuses": ORDER_STATUSES})


# ---------------------------------------------------------------------------
# Public & Discovery APIs
# ---------------------------------------------------------------------------

@app.get("/api/shops")
def api_list_shops(
    q: str = "",
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    accepting_only: bool = False,
    a3_only: bool = False,
    color_only: bool = False,
):
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT s.id, s.name, s.slug, s.description, s.logo_color, s.logo_text,
               s.address, s.city, s.latitude, s.longitude, s.working_hours,
               s.is_accepting_orders, s.qr_token, s.qr_active, s.services_json,
               p.bw_single_price, p.bw_double_price, p.color_single_price, p.color_double_price,
               p.a3_multiplier, p.binding_price, p.stapling_price, p.currency
        FROM shops s
        JOIN shop_pricing p ON p.shop_id = s.id
        WHERE s.status = 'active'
        ORDER BY s.id ASC
        """
    ).fetchall()
    conn.close()

    results = []
    q_lower = q.strip().lower()
    for r in rows:
        item = dict(r)
        services = json.loads(item.pop("services_json") or "{}")
        item["services"] = services

        if accepting_only and not item["is_accepting_orders"]:
            continue
        if a3_only and not services.get("a3"):
            continue
        if color_only and not services.get("color"):
            continue
        if q_lower:
            haystack = f"{item['name']} {item['address']} {item['city']} {item['description']}".lower()
            if q_lower not in haystack:
                continue

        if lat is not None and lng is not None:
            item["distance_km"] = haversine_km(lat, lng, item["latitude"], item["longitude"])
        else:
            item["distance_km"] = None
        results.append(item)

    if lat is not None and lng is not None:
        results.sort(key=lambda x: x["distance_km"] if x["distance_km"] is not None else 9999)

    return {"shops": results}


@app.get("/api/qr/{qr_token}/svg")
def api_qr_svg(request: Request, qr_token: str):
    conn = get_connection()
    shop = conn.execute("SELECT id, name, qr_active FROM shops WHERE qr_token = ?", (qr_token,)).fetchone()
    conn.close()
    if not shop:
        raise HTTPException(status_code=404, detail="QR غير موجود")
    base_url = str(request.base_url).rstrip("/")
    target_url = f"{base_url}/s/{qr_token}"
    svg = generate_qr_svg(target_url, module_size=8, border=4)
    return Response(content=svg, media_type="image/svg+xml")


@app.get("/api/qr/{qr_token}/png")
def api_qr_png(request: Request, qr_token: str):
    conn = get_connection()
    shop = conn.execute("SELECT id, name, qr_active FROM shops WHERE qr_token = ?", (qr_token,)).fetchone()
    conn.close()
    if not shop:
        raise HTTPException(status_code=404, detail="QR غير موجود")
    base_url = str(request.base_url).rstrip("/")
    target_url = f"{base_url}/s/{qr_token}"
    png_bytes = generate_qr_png_bytes(target_url, module_size=12, border=4)
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"Content-Disposition": f'attachment; filename="copylink-qr-{qr_token}.png"'},
    )


# ---------------------------------------------------------------------------
# Client Order Creation & Tracking APIs
# ---------------------------------------------------------------------------

@app.post("/api/orders")
async def api_create_order(
    request: Request,
    qr_token: str = Form(...),
    copies: int = Form(1),
    color_mode: str = Form("bw"),
    sides: str = Form("single"),
    paper_size: str = Form("A4"),
    finishing: str = Form("none"),
    notes: str = Form(""),
    customer_alias: str = Form("عميل"),
    files: List[UploadFile] = File(...),
):
    ip = client_ip(request)
    if not rate_limiter.allow(f"create_order:{ip}", max_requests=10, window_seconds=60):
        raise HTTPException(status_code=429, detail="تم تجاوز الحد المسموح للطلبات المتكررة. يرجى الانتظار قليلاً.")

    if copies < 1 or copies > 500:
        raise HTTPException(status_code=400, detail="عدد النسخ يجب أن يكون بين 1 و 500")
    if color_mode not in ("bw", "color"):
        raise HTTPException(status_code=400, detail="خيار الألوان غير صالح")
    if sides not in ("single", "double"):
        raise HTTPException(status_code=400, detail="خيار الوجهين غير صالح")
    if paper_size not in ("A4", "A3"):
        raise HTTPException(status_code=400, detail="حجم الورق غير صالح")
    if finishing not in ("none", "stapling", "binding"):
        raise HTTPException(status_code=400, detail="خيار التجليد/التدبيس غير صالح")
    if not files:
        raise HTTPException(status_code=400, detail="يرجى رفع ملف واحد على الأقل")

    conn = get_connection()
    shop = conn.execute(
        """
        SELECT s.*, p.bw_single_price, p.bw_double_price, p.color_single_price,
               p.color_double_price, p.a3_multiplier, p.binding_price, p.stapling_price, p.currency
        FROM shops s
        JOIN shop_pricing p ON p.shop_id = s.id
        WHERE s.qr_token = ?
        """,
        (qr_token,),
    ).fetchone()

    if not shop:
        conn.close()
        raise HTTPException(status_code=404, detail="المحل غير موجود")
    if not shop["qr_active"] or shop["status"] != "active":
        conn.close()
        raise HTTPException(status_code=403, detail="المحل أو رمز QR غير متاح حالياً")
    if not shop["is_accepting_orders"]:
        conn.close()
        raise HTTPException(status_code=400, detail="المحل لا يستقبل طلبات حالياً")

    services = json.loads(shop["services_json"] or "{}")
    if paper_size == "A3" and not services.get("a3", False):
        conn.close()
        raise HTTPException(status_code=400, detail="هذا المحل لا يدعم ورق A3 حالياً")

    # Validate file types before creating order
    file_payloads = []
    for f in files:
        if not is_allowed_file(f.filename or ""):
            conn.close()
            raise HTTPException(status_code=400, detail=f"نوع الملف غير مدعوم: {f.filename}")
        content = await f.read()
        file_payloads.append((f.filename or "file", f.content_type or "application/octet-stream", content))

    ts = now_iso()
    order_number = generate_order_number()
    while conn.execute("SELECT 1 FROM orders WHERE order_number = ?", (order_number,)).fetchone():
        order_number = generate_order_number()
    secret_code = generate_secret_code()
    alias_clean = (customer_alias or "عميل").strip()[:40] or "عميل"

    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO orders (order_number, secret_code, shop_id, customer_alias, status,
                            copies, color_mode, sides, paper_size, finishing, notes,
                            total_pages, estimated_price, created_at, updated_at)
        VALUES (?, ?, ?, ?, 'new', ?, ?, ?, ?, ?, ?, 1, 0, ?, ?)
        """,
        (
            order_number, secret_code, shop["id"], alias_clean,
            copies, color_mode, sides, paper_size, finishing, notes.strip()[:500], ts, ts
        ),
    )
    order_id = cur.lastrowid

    total_pages = 0
    saved_files = []
    try:
        for orig_name, mime, content in file_payloads:
            rel_path, safe_name, pages = save_uploaded_file(shop["id"], order_id, orig_name, content)
            total_pages += pages
            cur.execute(
                """
                INSERT INTO order_files (order_id, shop_id, original_filename, stored_filename,
                                         mime_type, file_size, page_count, is_deleted, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (order_id, shop["id"], safe_name, rel_path, mime, len(content), pages, ts),
            )
            fid = cur.lastrowid
            saved_files.append({
                "id": fid,
                "filename": safe_name,
                "page_count": pages,
                "file_size": len(content),
                "token": create_file_token(fid, shop["id"], order_id),
            })
    except ValueError as ve:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=400, detail=str(ve))

    est_price = calculate_estimated_price(
        dict(shop), total_pages, copies, color_mode, sides, paper_size, finishing
    )
    cur.execute(
        "UPDATE orders SET total_pages = ?, estimated_price = ? WHERE id = ?",
        (total_pages, est_price, order_id),
    )
    cur.execute(
        "INSERT INTO order_status_history (order_id, status, note, actor_role, created_at) VALUES (?, 'new', ?, 'customer', ?)",
        (order_id, "تم إرسال الطلب من قبل العميل عبر QR Code", ts),
    )
    cur.execute(
        "INSERT INTO order_messages (order_id, sender_role, message_type, content, created_at) VALUES (?, 'customer', 'status_update', ?, ?)",
        (order_id, f"طلب جديد ({total_pages} صفحة × {copies} نسخة). السعر التقديري: {est_price} {shop['currency']}", ts),
    )
    conn.commit()
    conn.close()

    # Notify shop dashboard in real time
    await sse_hub.publish_shop(
        shop["id"],
        "new_order",
        {
            "order_id": order_id,
            "order_number": order_number,
            "customer_alias": alias_clean,
            "total_pages": total_pages,
            "copies": copies,
            "estimated_price": est_price,
            "currency": shop["currency"],
            "created_at": ts,
        },
    )

    return {
        "order_number": order_number,
        "secret_code": secret_code,
        "shop_name": shop["name"],
        "total_pages": total_pages,
        "estimated_price": est_price,
        "currency": shop["currency"],
        "status": "new",
        "status_label": STATUS_LABELS["new"],
        "files": saved_files,
    }


def _fetch_verified_order(conn, order_number: str, secret_code: str):
    row = conn.execute(
        """
        SELECT o.*, s.name AS shop_name, s.logo_color, s.logo_text, s.address AS shop_address,
               s.working_hours AS shop_hours, p.currency
        FROM orders o
        JOIN shops s ON s.id = o.shop_id
        JOIN shop_pricing p ON p.shop_id = s.id
        WHERE UPPER(o.order_number) = UPPER(?) AND UPPER(o.secret_code) = UPPER(?)
        """,
        (order_number.strip(), secret_code.strip()),
    ).fetchone()
    return row


class TrackRequest(BaseModel):
    order_number: str
    secret_code: str


@app.post("/api/track")
def api_track_order(request: Request, body: TrackRequest):
    ip = client_ip(request)
    if not rate_limiter.allow(f"track:{ip}", max_requests=30, window_seconds=60):
        raise HTTPException(status_code=429, detail="محاولات كثيرة جداً، يرجى المحاولة بعد دقيقة")

    conn = get_connection()
    order = _fetch_verified_order(conn, body.order_number, body.secret_code)
    if not order:
        conn.close()
        raise HTTPException(status_code=404, detail="رقم الطلب أو الرمز السري غير صحيح")

    files = conn.execute(
        "SELECT id, original_filename, mime_type, file_size, page_count, is_deleted FROM order_files WHERE order_id = ?",
        (order["id"],),
    ).fetchall()
    history = conn.execute(
        "SELECT status, note, actor_role, created_at FROM order_status_history WHERE order_id = ? ORDER BY id ASC",
        (order["id"],),
    ).fetchall()
    messages = conn.execute(
        "SELECT id, sender_role, message_type, content, created_at FROM order_messages WHERE order_id = ? ORDER BY id ASC",
        (order["id"],),
    ).fetchall()
    conn.close()

    order_dict = dict(order)
    order_dict.pop("secret_code", None)
    order_dict["status_label"] = STATUS_LABELS.get(order_dict["status"], order_dict["status"])
    order_dict["files"] = [
        {
            **dict(f),
            "token": create_file_token(f["id"], order["shop_id"], order["id"]),
        }
        for f in files
    ]
    order_dict["history"] = [
        {**dict(h), "status_label": STATUS_LABELS.get(h["status"], h["status"])}
        for h in history
    ]
    order_dict["messages"] = [dict(m) for m in messages]
    return order_dict


class CustomerApproveRequest(BaseModel):
    order_number: str
    secret_code: str
    approved: bool


@app.post("/api/track/approve")
async def api_customer_approve(body: CustomerApproveRequest):
    conn = get_connection()
    order = _fetch_verified_order(conn, body.order_number, body.secret_code)
    if not order:
        conn.close()
        raise HTTPException(status_code=404, detail="رقم الطلب أو الرمز السري غير صحيح")
    if order["status"] != "awaiting_approval":
        conn.close()
        raise HTTPException(status_code=400, detail="الطلب ليس في مرحلة انتظار موافقة العميل")

    ts = now_iso()
    new_status = "approved" if body.approved else "cancelled"
    note = "وافق العميل على السعر النهائي" if body.approved else "رفض العميل السعر وألغى الطلب"
    msg_content = (
        f"تمت موافقة العميل على السعر ({order['final_price']} {order['currency']}). يمكنكم البدء بالطباعة."
        if body.approved
        else "قام العميل برفض عرض السعر وإلغاء الطلب."
    )

    conn.execute("UPDATE orders SET status = ?, updated_at = ? WHERE id = ?", (new_status, ts, order["id"]))
    conn.execute(
        "INSERT INTO order_status_history (order_id, status, note, actor_role, created_at) VALUES (?, ?, ?, 'customer', ?)",
        (order["id"], new_status, note, ts),
    )
    conn.execute(
        "INSERT INTO order_messages (order_id, sender_role, message_type, content, created_at) VALUES (?, 'customer', 'status_update', ?, ?)",
        (order["id"], msg_content, ts),
    )
    conn.commit()
    conn.close()

    await sse_hub.publish_shop(
        order["shop_id"],
        "order_updated",
        {"order_id": order["id"], "order_number": order["order_number"], "status": new_status, "status_label": STATUS_LABELS[new_status]},
    )
    await sse_hub.publish_order(
        order["order_number"],
        "status_update",
        {"status": new_status, "status_label": STATUS_LABELS[new_status], "note": note},
    )

    return {"status": new_status, "status_label": STATUS_LABELS[new_status]}


class CustomerMessageRequest(BaseModel):
    order_number: str
    secret_code: str
    content: str


@app.post("/api/track/message")
async def api_customer_message(body: CustomerMessageRequest):
    text = body.content.strip()
    if not text:
        raise HTTPException(status_code=400, detail="الرسالة فارغة")

    conn = get_connection()
    order = _fetch_verified_order(conn, body.order_number, body.secret_code)
    if not order:
        conn.close()
        raise HTTPException(status_code=404, detail="بيانات الطلب غير صحيحة")

    ts = now_iso()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO order_messages (order_id, sender_role, message_type, content, created_at) VALUES (?, 'customer', 'text', ?, ?)",
        (order["id"], text[:1000], ts),
    )
    msg_id = cur.lastrowid
    conn.commit()
    conn.close()

    msg_obj = {"id": msg_id, "sender_role": "customer", "message_type": "text", "content": text[:1000], "created_at": ts}
    await sse_hub.publish_shop(order["shop_id"], "new_message", {"order_id": order["id"], "order_number": order["order_number"], "message": msg_obj})
    await sse_hub.publish_order(order["order_number"], "new_message", msg_obj)
    return msg_obj


class ComplaintRequest(BaseModel):
    order_number: str = ""
    shop_id: Optional[int] = None
    subject: str
    details: str


@app.post("/api/complaints")
def api_create_complaint(body: ComplaintRequest):
    if not body.subject.strip() or not body.details.strip():
        raise HTTPException(status_code=400, detail="يرجى إدخال عنوان وتفاصيل الشكوى")
    conn = get_connection()
    ts = now_iso()
    conn.execute(
        "INSERT INTO complaints (order_number, shop_id, subject, details, status, created_at) VALUES (?, ?, ?, ?, 'open', ?)",
        (body.order_number.strip(), body.shop_id, body.subject.strip()[:150], body.details.strip()[:1500], ts),
    )
    conn.commit()
    conn.close()
    return {"ok": True, "message": "تم استلام بلاغك بنجاح وسيتم مراجعته من قبل إدارة المنصة."}


# ---------------------------------------------------------------------------
# Secure File Access (Isolated per shop & tokenized)
# ---------------------------------------------------------------------------

@app.get("/api/files/{file_id}")
def api_get_file(
    file_id: int,
    token: Optional[str] = Query(default=None),
    download: bool = Query(default=False),
    session: Optional[dict] = Depends(get_current_session),
):
    conn = get_connection()
    f = conn.execute("SELECT * FROM order_files WHERE id = ?", (file_id,)).fetchone()
    conn.close()

    if not f:
        raise HTTPException(status_code=404, detail="الملف غير موجود")
    if f["is_deleted"]:
        raise HTTPException(status_code=410, detail="تم حذف هذا الملف تلقائياً وفق سياسة الخصوصية بعد اكتمال الطلب")

    authorized = False
    if token and verify_file_token(f["id"], f["shop_id"], f["order_id"], token):
        authorized = True
    elif session and session.get("role") == "shop_owner" and session.get("sid") == f["shop_id"]:
        authorized = True
    elif session and session.get("role") == "admin":
        authorized = True

    if not authorized:
        raise HTTPException(status_code=403, detail="غير مصرح لك بالوصول إلى هذا الملف")

    path = get_file_path(f["stored_filename"])
    if not path.exists():
        raise HTTPException(status_code=404, detail="الملف غير متوفر على الخادم")

    disposition = "attachment" if download else "inline"
    return FileResponse(
        path=str(path),
        media_type=f["mime_type"],
        headers={
            "Content-Disposition": f'{disposition}; filename="{f["original_filename"]}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


# ---------------------------------------------------------------------------
# Auth APIs (Shop Owners & Admin)
# ---------------------------------------------------------------------------

class ShopRegisterRequest(BaseModel):
    full_name: str
    email: str
    password: str
    shop_name: str
    address: str
    city: str = "البصرة"
    working_hours: str = "8:00 صباحاً - 9:00 مساءً"
    description: str = ""
    latitude: float = 30.5085
    longitude: float = 47.7804


@app.post("/api/auth/register-shop")
def api_register_shop(body: ShopRegisterRequest, response: Response):
    email = body.email.strip().lower()
    if not re.match(r"^[^@]+@[^@]+\.[^@]+$", email):
        raise HTTPException(status_code=400, detail="البريد الإلكتروني غير صالح")
    if len(body.password) < 6:
        raise HTTPException(status_code=400, detail="كلمة المرور يجب أن تكون 6 أحرف على الأقل")

    conn = get_connection()
    if conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
        conn.close()
        raise HTTPException(status_code=409, detail="البريد الإلكتروني مسجل مسبقاً")

    ts = now_iso()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO users (email, password_hash, role, full_name, created_at) VALUES (?, ?, 'shop_owner', ?, ?)",
        (email, hash_password(body.password), body.full_name.strip(), ts),
    )
    user_id = cur.lastrowid

    slug_base = re.sub(r"[^a-z0-9]+", "-", email.split("@")[0]).strip("-") or "shop"
    slug = f"{slug_base}-{user_id}"
    qr_token = generate_qr_token()
    logo_text = body.shop_name.strip()[:6] or "CL"
    services = {"bw": True, "color": True, "double_sided": True, "a4": True, "a3": True, "binding": True, "stapling": True}

    cur.execute(
        """
        INSERT INTO shops (owner_id, name, slug, description, logo_color, logo_text, address, city,
                           latitude, longitude, working_hours, is_accepting_orders, status, qr_token, qr_active, services_json, created_at)
        VALUES (?, ?, ?, ?, '#1E3A8A', ?, ?, ?, ?, ?, ?, 1, 'pending', ?, 1, ?, ?)
        """,
        (
            user_id, body.shop_name.strip(), slug, body.description.strip(), logo_text,
            body.address.strip(), body.city.strip(), body.latitude, body.longitude,
            body.working_hours.strip(), qr_token, json.dumps(services, ensure_ascii=False), ts
        ),
    )
    shop_id = cur.lastrowid
    cur.execute(
        "INSERT INTO shop_pricing (shop_id, updated_at) VALUES (?, ?)",
        (shop_id, ts),
    )
    conn.commit()
    conn.close()

    token = create_session_token(user_id, "shop_owner", shop_id)
    response.set_cookie(SESSION_COOKIE_NAME, token, httponly=True, samesite="lax", max_age=86400 * 7)
    return {"ok": True, "shop_id": shop_id, "qr_token": qr_token, "status": "pending"}


class LoginRequest(BaseModel):
    email: str
    password: str


@app.post("/api/auth/login")
def api_login(body: LoginRequest, response: Response):
    conn = get_connection()
    user = conn.execute("SELECT * FROM users WHERE email = ?", (body.email.strip().lower(),)).fetchone()
    if not user or not verify_password(body.password, user["password_hash"]):
        conn.close()
        raise HTTPException(status_code=401, detail="البريد الإلكتروني أو كلمة المرور غير صحيحة")
    if not user["is_active"]:
        conn.close()
        raise HTTPException(status_code=403, detail="تم إيقاف هذا الحساب من قبل إدارة المنصة")

    shop_id = None
    if user["role"] == "shop_owner":
        s = conn.execute("SELECT id FROM shops WHERE owner_id = ?", (user["id"],)).fetchone()
        shop_id = s["id"] if s else None
    conn.close()

    token = create_session_token(user["id"], user["role"], shop_id)
    response.set_cookie(SESSION_COOKIE_NAME, token, httponly=True, samesite="lax", max_age=86400 * 7)
    return {"ok": True, "role": user["role"], "shop_id": shop_id, "full_name": user["full_name"]}


@app.post("/api/auth/logout")
def api_logout(response: Response):
    response.delete_cookie(SESSION_COOKIE_NAME)
    return {"ok": True}


@app.get("/api/auth/me")
def api_me(session: Optional[dict] = Depends(get_current_session)):
    if not session:
        return {"authenticated": False}
    return {"authenticated": True, "user_id": session["uid"], "role": session["role"], "shop_id": session.get("sid")}


# ---------------------------------------------------------------------------
# Shop Owner Dashboard APIs (Strictly Scoped to session["sid"])
# ---------------------------------------------------------------------------

@app.get("/api/shop/dashboard")
def api_shop_dashboard(status: str = "", session: dict = Depends(require_shop_owner)):
    shop_id = session["sid"]
    conn = get_connection()
    shop = conn.execute("SELECT * FROM shops WHERE id = ?", (shop_id,)).fetchone()
    pricing = conn.execute("SELECT * FROM shop_pricing WHERE shop_id = ?", (shop_id,)).fetchone()

    query = "SELECT * FROM orders WHERE shop_id = ?"
    params: list = [shop_id]
    if status and status in STATUS_LABELS:
        query += " AND status = ?"
        params.append(status)
    query += " ORDER BY id DESC"
    orders = conn.execute(query, params).fetchall()

    counts_raw = conn.execute(
        "SELECT status, COUNT(*) AS cnt FROM orders WHERE shop_id = ? GROUP BY status",
        (shop_id,),
    ).fetchall()
    conn.close()

    counts = {r["status"]: r["cnt"] for r in counts_raw}
    shop_dict = dict(shop)
    shop_dict["services"] = json.loads(shop_dict.pop("services_json") or "{}")

    orders_list = []
    for o in orders:
        od = dict(o)
        od.pop("secret_code", None)
        od["status_label"] = STATUS_LABELS.get(od["status"], od["status"])
        orders_list.append(od)

    return {
        "shop": shop_dict,
        "pricing": dict(pricing),
        "orders": orders_list,
        "counts": counts,
    }


@app.get("/api/shop/orders/{order_id}")
def api_shop_order_detail(order_id: int, session: dict = Depends(require_shop_owner)):
    shop_id = session["sid"]
    conn = get_connection()
    order = conn.execute("SELECT * FROM orders WHERE id = ? AND shop_id = ?", (order_id, shop_id)).fetchone()
    if not order:
        conn.close()
        raise HTTPException(status_code=404, detail="الطلب غير موجود")

    files = conn.execute(
        "SELECT id, original_filename, mime_type, file_size, page_count, is_deleted FROM order_files WHERE order_id = ?",
        (order_id,),
    ).fetchall()
    history = conn.execute(
        "SELECT status, note, actor_role, created_at FROM order_status_history WHERE order_id = ? ORDER BY id ASC",
        (order_id,),
    ).fetchall()
    messages = conn.execute(
        "SELECT id, sender_role, message_type, content, created_at FROM order_messages WHERE order_id = ? ORDER BY id ASC",
        (order_id,),
    ).fetchall()
    pricing = conn.execute("SELECT currency FROM shop_pricing WHERE shop_id = ?", (shop_id,)).fetchone()
    conn.close()

    od = dict(order)
    od.pop("secret_code", None)
    od["status_label"] = STATUS_LABELS.get(od["status"], od["status"])
    od["currency"] = pricing["currency"] if pricing else "د.ع"
    od["files"] = [
        {**dict(f), "token": create_file_token(f["id"], shop_id, order_id)}
        for f in files
    ]
    od["history"] = [
        {**dict(h), "status_label": STATUS_LABELS.get(h["status"], h["status"])}
        for h in history
    ]
    od["messages"] = [dict(m) for m in messages]
    return od


class QuoteRequest(BaseModel):
    final_price: float
    estimated_completion_time: str
    is_custom_quote: bool = False
    note: str = ""


@app.post("/api/shop/orders/{order_id}/quote")
async def api_shop_send_quote(order_id: int, body: QuoteRequest, session: dict = Depends(require_shop_owner)):
    if body.final_price <= 0:
        raise HTTPException(status_code=400, detail="السعر يجب أن يكون أكبر من صفر")
    shop_id = session["sid"]
    conn = get_connection()
    order = conn.execute("SELECT * FROM orders WHERE id = ? AND shop_id = ?", (order_id, shop_id)).fetchone()
    if not order:
        conn.close()
        raise HTTPException(status_code=404, detail="الطلب غير موجود")
    pricing = conn.execute("SELECT currency FROM shop_pricing WHERE shop_id = ?", (shop_id,)).fetchone()
    currency = pricing["currency"] if pricing else "د.ع"

    ts = now_iso()
    conn.execute(
        """
        UPDATE orders
        SET final_price = ?, estimated_completion_time = ?, is_custom_quote = ?,
            status = 'awaiting_approval', updated_at = ?
        WHERE id = ?
        """,
        (body.final_price, body.estimated_completion_time.strip(), 1 if body.is_custom_quote else 0, ts, order_id),
    )
    hist_note = f"تم إرسال السعر النهائي: {body.final_price} {currency} | الوقت المتوقع: {body.estimated_completion_time}"
    if body.note.strip():
        hist_note += f" ({body.note.strip()})"
    conn.execute(
        "INSERT INTO order_status_history (order_id, status, note, actor_role, created_at) VALUES (?, 'awaiting_approval', ?, 'shop_owner', ?)",
        (order_id, hist_note, ts),
    )
    conn.execute(
        "INSERT INTO order_messages (order_id, sender_role, message_type, content, created_at) VALUES (?, 'shop_owner', 'price_quote', ?, ?)",
        (order_id, hist_note, ts),
    )
    conn.commit()
    conn.close()

    await sse_hub.publish_order(
        order["order_number"],
        "price_quote",
        {
            "final_price": body.final_price,
            "currency": currency,
            "estimated_completion_time": body.estimated_completion_time,
            "status": "awaiting_approval",
            "status_label": STATUS_LABELS["awaiting_approval"],
        },
    )
    return {"ok": True, "status": "awaiting_approval", "status_label": STATUS_LABELS["awaiting_approval"]}


class StatusUpdateRequest(BaseModel):
    status: str
    note: str = ""


@app.post("/api/shop/orders/{order_id}/status")
async def api_shop_update_status(order_id: int, body: StatusUpdateRequest, session: dict = Depends(require_shop_owner)):
    if body.status not in STATUS_LABELS:
        raise HTTPException(status_code=400, detail="حالة غير صالحة")
    shop_id = session["sid"]
    conn = get_connection()
    order = conn.execute("SELECT * FROM orders WHERE id = ? AND shop_id = ?", (order_id, shop_id)).fetchone()
    if not order:
        conn.close()
        raise HTTPException(status_code=404, detail="الطلب غير موجود")

    # Enforce customer approval before printing
    if body.status == "printing" and order["status"] not in ("approved", "printing"):
        conn.close()
        raise HTTPException(status_code=400, detail="لا يمكن بدء الطباعة قبل موافقة العميل على السعر")

    ts = now_iso()
    note = body.note.strip() or f"تم تحديث حالة الطلب إلى: {STATUS_LABELS[body.status]}"
    conn.execute("UPDATE orders SET status = ?, updated_at = ? WHERE id = ?", (body.status, ts, order_id))
    conn.execute(
        "INSERT INTO order_status_history (order_id, status, note, actor_role, created_at) VALUES (?, ?, ?, 'shop_owner', ?)",
        (order_id, body.status, note, ts),
    )
    conn.execute(
        "INSERT INTO order_messages (order_id, sender_role, message_type, content, created_at) VALUES (?, 'shop_owner', 'status_update', ?, ?)",
        (order_id, note, ts),
    )
    conn.commit()
    conn.close()

    await sse_hub.publish_order(
        order["order_number"],
        "status_update",
        {"status": body.status, "status_label": STATUS_LABELS[body.status], "note": note},
    )
    return {"ok": True, "status": body.status, "status_label": STATUS_LABELS[body.status]}


class ShopMessageRequest(BaseModel):
    content: str


@app.post("/api/shop/orders/{order_id}/message")
async def api_shop_message(order_id: int, body: ShopMessageRequest, session: dict = Depends(require_shop_owner)):
    text = body.content.strip()
    if not text:
        raise HTTPException(status_code=400, detail="الرسالة فارغة")
    shop_id = session["sid"]
    conn = get_connection()
    order = conn.execute("SELECT * FROM orders WHERE id = ? AND shop_id = ?", (order_id, shop_id)).fetchone()
    if not order:
        conn.close()
        raise HTTPException(status_code=404, detail="الطلب غير موجود")
    ts = now_iso()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO order_messages (order_id, sender_role, message_type, content, created_at) VALUES (?, 'shop_owner', 'text', ?, ?)",
        (order_id, text[:1000], ts),
    )
    msg_id = cur.lastrowid
    conn.commit()
    conn.close()

    msg_obj = {"id": msg_id, "sender_role": "shop_owner", "message_type": "text", "content": text[:1000], "created_at": ts}
    await sse_hub.publish_order(order["order_number"], "new_message", msg_obj)
    return msg_obj


class PricingUpdateRequest(BaseModel):
    bw_single_price: float
    bw_double_price: float
    color_single_price: float
    color_double_price: float
    a3_multiplier: float
    binding_price: float
    stapling_price: float


@app.put("/api/shop/pricing")
def api_shop_update_pricing(body: PricingUpdateRequest, session: dict = Depends(require_shop_owner)):
    shop_id = session["sid"]
    conn = get_connection()
    conn.execute(
        """
        UPDATE shop_pricing
        SET bw_single_price = ?, bw_double_price = ?, color_single_price = ?, color_double_price = ?,
            a3_multiplier = ?, binding_price = ?, stapling_price = ?, updated_at = ?
        WHERE shop_id = ?
        """,
        (
            body.bw_single_price, body.bw_double_price, body.color_single_price, body.color_double_price,
            body.a3_multiplier, body.binding_price, body.stapling_price, now_iso(), shop_id
        ),
    )
    conn.commit()
    conn.close()
    return {"ok": True}


class ShopSettingsRequest(BaseModel):
    name: str
    description: str
    address: str
    city: str
    latitude: float
    longitude: float
    working_hours: str
    is_accepting_orders: bool
    logo_color: str = "#1E3A8A"
    logo_text: str = "CL"
    services: dict


@app.put("/api/shop/settings")
def api_shop_update_settings(body: ShopSettingsRequest, session: dict = Depends(require_shop_owner)):
    shop_id = session["sid"]
    conn = get_connection()
    conn.execute(
        """
        UPDATE shops
        SET name = ?, description = ?, address = ?, city = ?, latitude = ?, longitude = ?,
            working_hours = ?, is_accepting_orders = ?, logo_color = ?, logo_text = ?, services_json = ?
        WHERE id = ?
        """,
        (
            body.name.strip(), body.description.strip(), body.address.strip(), body.city.strip(),
            body.latitude, body.longitude, body.working_hours.strip(),
            1 if body.is_accepting_orders else 0, body.logo_color.strip(), body.logo_text.strip()[:6],
            json.dumps(body.services, ensure_ascii=False), shop_id
        ),
    )
    conn.commit()
    conn.close()
    return {"ok": True}


class QRToggleRequest(BaseModel):
    qr_active: bool


@app.post("/api/shop/qr/toggle")
def api_shop_qr_toggle(body: QRToggleRequest, session: dict = Depends(require_shop_owner)):
    shop_id = session["sid"]
    conn = get_connection()
    conn.execute("UPDATE shops SET qr_active = ? WHERE id = ?", (1 if body.qr_active else 0, shop_id))
    conn.commit()
    conn.close()
    return {"ok": True, "qr_active": body.qr_active}


@app.post("/api/shop/qr/regenerate")
def api_shop_qr_regenerate(session: dict = Depends(require_shop_owner)):
    shop_id = session["sid"]
    new_token = generate_qr_token()
    conn = get_connection()
    conn.execute("UPDATE shops SET qr_token = ?, qr_active = 1 WHERE id = ?", (new_token, shop_id))
    conn.commit()
    conn.close()
    return {"ok": True, "qr_token": new_token, "qr_active": True}


# ---------------------------------------------------------------------------
# SSE Real-Time Event Streams
# ---------------------------------------------------------------------------

@app.get("/api/events/shop")
async def sse_shop_events(request: Request, session: dict = Depends(require_shop_owner)):
    shop_id = session["sid"]
    q = sse_hub.subscribe_shop(shop_id)

    async def event_stream():
        try:
            yield "data: {\"type\":\"connected\"}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=20.0)
                    yield f"data: {msg}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            sse_hub.unsubscribe_shop(shop_id, q)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@app.get("/api/events/order")
async def sse_order_events(request: Request, order_number: str, secret_code: str):
    conn = get_connection()
    order = _fetch_verified_order(conn, order_number, secret_code)
    conn.close()
    if not order:
        raise HTTPException(status_code=404, detail="بيانات الطلب غير صحيحة")

    onum = order["order_number"]
    q = sse_hub.subscribe_order(onum)

    async def event_stream():
        try:
            yield "data: {\"type\":\"connected\"}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=20.0)
                    yield f"data: {msg}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            sse_hub.unsubscribe_order(onum, q)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


# ---------------------------------------------------------------------------
# Admin Dashboard APIs
# ---------------------------------------------------------------------------

@app.get("/api/admin/overview")
def api_admin_overview(session: dict = Depends(require_admin)):
    conn = get_connection()
    shops = conn.execute(
        """
        SELECT s.*, u.email AS owner_email, u.full_name AS owner_name,
               (SELECT COUNT(*) FROM orders o WHERE o.shop_id = s.id) AS order_count
        FROM shops s
        JOIN users u ON u.id = s.owner_id
        ORDER BY s.id DESC
        """
    ).fetchall()
    users = conn.execute("SELECT id, email, role, full_name, is_active, created_at FROM users ORDER BY id DESC").fetchall()
    complaints = conn.execute(
        """
        SELECT c.*, s.name AS shop_name
        FROM complaints c
        LEFT JOIN shops s ON s.id = c.shop_id
        ORDER BY c.id DESC
        """
    ).fetchall()
    order_stats = conn.execute("SELECT status, COUNT(*) AS cnt FROM orders GROUP BY status").fetchall()
    total_orders = conn.execute("SELECT COUNT(*) AS cnt FROM orders").fetchone()["cnt"]
    active_files = conn.execute("SELECT COUNT(*) AS cnt FROM order_files WHERE is_deleted = 0").fetchone()["cnt"]
    conn.close()

    return {
        "kpis": {
            "total_shops": len(shops),
            "active_shops": sum(1 for s in shops if s["status"] == "active"),
            "pending_shops": sum(1 for s in shops if s["status"] == "pending"),
            "total_orders": total_orders,
            "active_files": active_files,
            "open_complaints": sum(1 for c in complaints if c["status"] != "resolved"),
        },
        "order_stats": {r["status"]: r["cnt"] for r in order_stats},
        "shops": [dict(s) for s in shops],
        "users": [dict(u) for u in users],
        "complaints": [dict(c) for c in complaints],
    }


class AdminShopStatusRequest(BaseModel):
    status: str


@app.post("/api/admin/shops/{shop_id}/status")
def api_admin_shop_status(shop_id: int, body: AdminShopStatusRequest, session: dict = Depends(require_admin)):
    if body.status not in ("active", "pending", "suspended"):
        raise HTTPException(status_code=400, detail="حالة غير صالحة")
    conn = get_connection()
    conn.execute("UPDATE shops SET status = ? WHERE id = ?", (body.status, shop_id))
    conn.commit()
    conn.close()
    return {"ok": True}


class AdminUserToggleRequest(BaseModel):
    is_active: bool


@app.post("/api/admin/users/{user_id}/toggle")
def api_admin_user_toggle(user_id: int, body: AdminUserToggleRequest, session: dict = Depends(require_admin)):
    if user_id == session["uid"]:
        raise HTTPException(status_code=400, detail="لا يمكنك إيقاف حسابك الحالي")
    conn = get_connection()
    conn.execute("UPDATE users SET is_active = ? WHERE id = ?", (1 if body.is_active else 0, user_id))
    conn.commit()
    conn.close()
    return {"ok": True}


class AdminComplaintUpdate(BaseModel):
    status: str
    admin_note: str = ""


@app.post("/api/admin/complaints/{complaint_id}")
def api_admin_update_complaint(complaint_id: int, body: AdminComplaintUpdate, session: dict = Depends(require_admin)):
    if body.status not in ("open", "in_review", "resolved"):
        raise HTTPException(status_code=400, detail="حالة غير صالحة")
    conn = get_connection()
    conn.execute(
        "UPDATE complaints SET status = ?, admin_note = ? WHERE id = ?",
        (body.status, body.admin_note.strip(), complaint_id),
    )
    conn.commit()
    conn.close()
    return {"ok": True}


class CleanupRequest(BaseModel):
    retention_hours: int = 48


@app.post("/api/admin/cleanup-files")
def api_admin_cleanup_files(body: CleanupRequest, session: dict = Depends(require_admin)):
    conn = get_connection()
    deleted = cleanup_expired_order_files(conn, retention_hours=max(0, body.retention_hours))
    conn.close()
    return {"ok": True, "deleted_files": deleted}
