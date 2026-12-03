"""Các hàm kiểm duyệt và bảo mật đầu vào theo chuẩn Cloudflare Security Audit."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Tuple
import urllib.parse

TRUSTED_GOOGLE_HOSTS: Tuple[str, ...] = (
    "one.google.com",
    "accounts.google.com",
    "myaccount.google.com",
)

_WS_PATH_RE = re.compile(r"^/devtools/(?:browser|page)/[A-Za-z0-9_.-]{1,128}$")
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def is_trusted_google_host(
    hostname: str,
    allowed_hosts: Tuple[str, ...] = TRUSTED_GOOGLE_HOSTS,
) -> bool:
    """Kiểm tra chính xác tên miền Google (chống giả mạo kiểu fakeone.google.com hoặc ?one.google.com)."""
    host = (hostname or "").strip().lower().rstrip(".")
    return host in allowed_hosts


def is_trusted_google_url(
    url: str,
    allowed_hosts: Tuple[str, ...] = TRUSTED_GOOGLE_HOSTS,
) -> bool:
    """Chỉ chấp nhận URL HTTPS trỏ đúng tới tên miền Google hợp lệ."""
    raw = (url or "").strip()
    if not raw or any(ch in raw for ch in ("\x00", "\r", "\n")):
        return False
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    if parsed.username or parsed.password:
        return False
    return is_trusted_google_host(parsed.hostname or "", allowed_hosts=allowed_hosts)


def validate_cdp_ws_url(ws_url: str) -> str:
    """
    Xác thực địa chỉ WebSocket CDP chỉ được phép trỏ tới loopback cục bộ (127.0.0.1 / localhost)
    với cổng hợp lệ (1..65535) và đường dẫn /devtools/... sạch.
    """
    raw = (ws_url or "").strip()
    if not raw or any(ch in raw for ch in ("\x00", "\r", "\n", " ", "@", "?", "#")):
        raise ValueError("Địa chỉ WebSocket CDP chứa ký tự không hợp lệ.")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme.lower() not in ("ws", "wss"):
        raise ValueError("Giao thức WebSocket CDP không hợp lệ.")
    host = (parsed.hostname or "").lower()
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("Từ chối kết nối CDP tới địa chỉ không phải loopback cục bộ.")
    port = parsed.port
    if port is None or not (1 <= port <= 65535):
        raise ValueError("Cổng WebSocket CDP nằm ngoài phạm vi 1-65535.")
    if not _WS_PATH_RE.match(parsed.path or ""):
        raise ValueError("Đường dẫn WebSocket CDP không đúng định dạng /devtools/.")
    return f"{parsed.scheme.lower()}://{host}:{port}{parsed.path}"


def validate_profile_dir_name(profile_dir: str) -> str:
    """Ngăn chặn lỗi chèn cờ dòng lệnh (--flag) hoặc path traversal qua tên thư mục Profile."""
    name = (profile_dir or "").strip()
    if not name:
        raise ValueError("Tên thư mục Profile không được để trống.")
    if name.startswith("-"):
        raise ValueError(f"Tên thư mục Profile không hợp lệ (bắt đầu bằng '-'): {name}")
    if any(bad in name for bad in ("\x00", "/", "\\", "..", "\r", "\n")):
        raise ValueError(f"Tên thư mục Profile chứa ký tự đường dẫn không an toàn: {name}")
    return name


def validate_user_data_path(user_data_dir: str | Path) -> Path:
    """Chuẩn hóa và xác thực đường dẫn thư mục User Data."""
    raw = str(user_data_dir or "").strip()
    if not raw or "\x00" in raw or "\n" in raw or "\r" in raw:
        raise ValueError("Đường dẫn thư mục User Data không hợp lệ.")
    return Path(raw).resolve()


def sanitize_csv_cell(value: Any) -> str:
    """
    Chống lỗ hổng CSV / Formula Injection (CWE-1236) khi xuất file CSV mở bằng Excel/Sheets:
    - Loại bỏ ký tự điều khiển nguy hiểm.
    - Chèn dấu nháy đơn (') trước mọi giá trị bắt đầu bằng =, +, -, @, Tab hoặc CR.
    """
    text = "" if value is None else str(value)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    stripped = text.lstrip(" ")
    if text.startswith(_FORMULA_PREFIXES) or stripped.startswith(_FORMULA_PREFIXES):
        return "'" + text
    return text
