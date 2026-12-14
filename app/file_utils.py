"""
File upload validation, safe storage, page counting (PDF/DOCX/Images), and retention cleanup.
"""
import io
import os
import re
import uuid
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Tuple

from pypdf import PdfReader
from docx import Document

BASE_DIR = Path(__file__).resolve().parent.parent
STORAGE_DIR = BASE_DIR / "storage" / "uploads"
STORAGE_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_EXTENSIONS = {".pdf", ".docx", ".doc", ".png", ".jpg", ".jpeg", ".webp"}
MAX_FILE_SIZE_BYTES = 25 * 1024 * 1024  # 25 MB


def sanitize_filename(filename: str) -> str:
    name = os.path.basename(filename or "file")
    name = re.sub(r"[^\w\.\-\u0600-\u06FF ]+", "_", name)
    return name[:120] or "document"


def get_extension(filename: str) -> str:
    return Path(filename or "").suffix.lower()


def is_allowed_file(filename: str) -> bool:
    return get_extension(filename) in ALLOWED_EXTENSIONS


def count_pages(file_bytes: bytes, ext: str) -> int:
    ext = ext.lower()
    if ext == ".pdf":
        try:
            reader = PdfReader(io.BytesIO(file_bytes))
            return max(1, len(reader.pages))
        except Exception:
            return 1
    elif ext == ".docx":
        # Try docProps/app.xml <Pages> first
        try:
            with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
                if "docProps/app.xml" in zf.namelist():
                    xml_data = zf.read("docProps/app.xml")
                    root = ET.fromstring(xml_data)
                    for elem in root.iter():
                        if elem.tag.endswith("Pages") and elem.text and elem.text.isdigit():
                            p = int(elem.text)
                            if p > 0:
                                return p
        except Exception:
            pass
        # Fallback: count explicit page breaks + approximate word/paragraph density
        try:
            doc = Document(io.BytesIO(file_bytes))
            breaks = 0
            words = 0
            for para in doc.paragraphs:
                words += len(para.text.split())
                for run in para.runs:
                    if "w:br" in run._element.xml and 'w:type="page"' in run._element.xml:
                        breaks += 1
            est = max(breaks + 1, (words // 320) + 1)
            return max(1, est)
        except Exception:
            return 1
    elif ext == ".doc":
        return max(1, len(file_bytes) // 35000)
    elif ext in {".png", ".jpg", ".jpeg", ".webp"}:
        return 1
    return 1


def save_uploaded_file(shop_id: int, order_id: int, original_filename: str, content: bytes) -> Tuple[str, str, int]:
    """
    Saves file to isolated shop/order directory.
    Returns (stored_relative_path, sanitized_original_name, page_count).
    """
    ext = get_extension(original_filename)
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError(f"نوع الملف غير مدعوم: {ext}")
    if len(content) > MAX_FILE_SIZE_BYTES:
        raise ValueError("حجم الملف يتجاوز الحد المسموح (25 ميجابايت)")
    if len(content) == 0:
        raise ValueError("الملف فارغ")

    safe_name = sanitize_filename(original_filename)
    unique_name = f"{uuid.uuid4().hex}{ext}"
    target_dir = STORAGE_DIR / str(shop_id) / str(order_id)
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / unique_name
    target_path.write_bytes(content)

    pages = count_pages(content, ext)
    rel_path = f"{shop_id}/{order_id}/{unique_name}"
    return rel_path, safe_name, pages


def get_file_path(stored_rel_path: str) -> Path:
    full = (STORAGE_DIR / stored_rel_path).resolve()
    if not str(full).startswith(str(STORAGE_DIR.resolve())):
        raise PermissionError("مسار ملف غير صالح")
    return full


def delete_physical_file(stored_rel_path: str) -> bool:
    try:
        p = get_file_path(stored_rel_path)
        if p.exists() and p.is_file():
            p.unlink()
            return True
    except Exception:
        pass
    return False


def cleanup_expired_order_files(conn, retention_hours: int = 48) -> int:
    """
    Deletes files for completed or cancelled orders older than retention_hours.
    Returns count of deleted files.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=retention_hours)).isoformat()
    rows = conn.execute(
        """
        SELECT f.id, f.stored_filename, o.id AS order_id
        FROM order_files f
        JOIN orders o ON o.id = f.order_id
        WHERE f.is_deleted = 0
          AND o.status IN ('completed', 'cancelled')
          AND o.updated_at <= ?
        """,
        (cutoff,),
    ).fetchall()

    deleted_count = 0
    now_iso = datetime.now(timezone.utc).isoformat()
    touched_orders = set()
    for row in rows:
        delete_physical_file(row["stored_filename"])
        conn.execute("UPDATE order_files SET is_deleted = 1 WHERE id = ?", (row["id"],))
        touched_orders.add(row["order_id"])
        deleted_count += 1

    for oid in touched_orders:
        conn.execute("UPDATE orders SET files_deleted_at = ? WHERE id = ?", (now_iso, oid))
    conn.commit()
    return deleted_count
