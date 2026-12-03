"""Quét danh sách Profile Chrome cùng toàn bộ các tài khoản Google (mail chính & mail con) bên trong."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import socket
import subprocess
from typing import Dict, List, Optional, Tuple
import urllib.parse
import winreg

from security_utils import (
    is_trusted_google_url,
    validate_cdp_ws_url,
    validate_profile_dir_name,
    validate_user_data_path,
)

GOOGLE_ONE_HOME_URL = "https://one.google.com/home?g1_landing_page=1"
GOOGLE_ONE_PLANS_URL = "https://one.google.com/plans"
GOOGLE_ONE_SETTINGS_URL = "https://one.google.com/settings"
GOOGLE_SIGNOUT_OPTIONS_URL = (
    "https://accounts.google.com/SignOutOptions?hl=vi&continue="
    + urllib.parse.quote(GOOGLE_ONE_HOME_URL, safe="")
)


def canonicalize_google_email(email: str) -> str:
    """
    Chuẩn hóa địa chỉ email Google để so khớp chính xác (tránh trùng lặp do dấu chấm trên Gmail
    hoặc tên miền @googlemail.com vs @gmail.com).
    """
    cleaned = (email or "").strip().lower()
    if "@" not in cleaned:
        return cleaned
    local, domain = cleaned.split("@", 1)
    if domain in ("gmail.com", "googlemail.com"):
        local = local.split("+", 1)[0].replace(".", "")
        domain = "gmail.com"
    return f"{local}@{domain}"


def is_same_google_email(email_a: str, email_b: str) -> bool:
    if not email_a or not email_b:
        return False
    return canonicalize_google_email(email_a) == canonicalize_google_email(email_b)


def build_google_one_url_for_account(base_url: str, email: str = "", authuser_idx: Optional[int] = None) -> str:
    """Tạo URL Google One trỏ đích danh vào một tài khoản (mail chính hoặc mail con)."""
    sep = "&" if "?" in base_url else "?"
    if email and "@" in email:
        return f"{base_url}{sep}authuser={urllib.parse.quote(email.strip())}"
    if authuser_idx is not None and authuser_idx >= 0:
        return f"{base_url}{sep}authuser={authuser_idx}"
    return base_url


@dataclass
class ProfileAccountEntry:
    """Một tài khoản Google (Mail chính hoặc Mail con) nằm trong một Profile Chrome."""

    email: str
    full_name: str = ""
    is_primary: bool = False
    index_hint: int = 0  # 0 = Mail chính (u/0), 1 = Mail con #1 (u/1), ...

    @property
    def role_label(self) -> str:
        if self.is_primary or self.index_hint == 0:
            return "Mail chính (u/0)"
        return f"Mail con #{self.index_hint} (u/{self.index_hint})"


@dataclass
class ChromeProfileInfo:
    """Thông tin một Profile trình duyệt Chrome trên máy kèm danh sách các mail bên trong."""

    user_data_dir: str
    profile_dir: str
    display_name: str
    email: str                                                    # Email chính hiển thị đại diện
    gaia_name: str
    is_default_user_data: bool
    known_accounts: List[ProfileAccountEntry] = field(default_factory=list)

    @property
    def unique_key(self) -> str:
        return f"{Path(self.user_data_dir).resolve()}::{self.profile_dir}"

    @property
    def full_profile_path(self) -> Path:
        return Path(self.user_data_dir) / self.profile_dir

    def row_key_for_email(self, email: str = "") -> str:
        """Khóa định danh duy nhất cho từng dòng (Profile + Email cụ thể)."""
        if not email or "@" not in email:
            return f"{self.unique_key}::__no_email__"
        return f"{self.unique_key}::{canonicalize_google_email(email)}"


def get_default_chrome_user_data_dir() -> Path:
    """Trả về đường dẫn thư mục User Data mặc định của Google Chrome trên Windows."""
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    if local_app_data:
        return Path(local_app_data) / "Google" / "Chrome" / "User Data"
    return Path.home() / "AppData" / "Local" / "Google" / "Chrome" / "User Data"


def is_default_chrome_data_dir(user_data_dir: str | Path) -> bool:
    """
    Kiểm tra xem đường dẫn có trùng với thư mục User Data mặc định của Google Chrome không.
    """
    try:
        target = Path(user_data_dir).resolve()
    except Exception:
        return False

    local_app_data = os.environ.get("LOCALAPPDATA", "")
    if not local_app_data:
        return False

    default_candidates = [
        Path(local_app_data) / "Google" / "Chrome" / "User Data",
        Path(local_app_data) / "Google" / "Chrome Beta" / "User Data",
        Path(local_app_data) / "Google" / "Chrome SxS" / "User Data",
    ]
    for cand in default_candidates:
        try:
            if target == cand.resolve():
                return True
        except Exception:
            continue
    return False


def find_chrome_executable() -> Optional[str]:
    """Tự động tìm đường dẫn tệp thực thi chrome.exe trên Windows."""
    reg_paths = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"),
    ]
    for hive, subkey in reg_paths:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                val, _ = winreg.QueryValueEx(key, "")
                if val and Path(val).is_file():
                    return str(Path(val))
        except OSError:
            pass

    candidates = [
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def _natural_profile_sort_key(profile_dir: str) -> Tuple[int, int, str]:
    if profile_dir == "Default":
        return (0, 0, "Default")
    match = re.match(r"^Profile\s+(\d+)$", profile_dir, flags=re.IGNORECASE)
    if match:
        return (1, int(match.group(1)), profile_dir)
    return (2, 0, profile_dir.lower())


def _read_json_shared(path: Path) -> Dict:
    try:
        if not path.is_file():
            return {}
        raw = path.read_text(encoding="utf-8", errors="replace")
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _extract_accounts_from_preferences(
    pref_path: Path,
    primary_email_hint: str = "",
    primary_gaia_hint: str = "",
) -> Tuple[str, List[ProfileAccountEntry]]:
    """
    Trích xuất tên hiển thị của Profile và TOÀN BỘ danh sách tài khoản Google
    (cả Mail chính lẫn các Mail con đăng nhập chung phiên) từ tệp `Preferences`.
    """
    data = _read_json_shared(pref_path)
    display_name = ""
    raw_entries: List[Tuple[str, str]] = []  # [(email, full_name), ...]

    if primary_email_hint and "@" in primary_email_hint:
        raw_entries.append((primary_email_hint.strip().lower(), primary_gaia_hint.strip()))

    if data:
        profile_sec = data.get("profile") if isinstance(data.get("profile"), dict) else {}
        display_name = str(profile_sec.get("name") or "").strip()

        # google.services chứa tài khoản đồng bộ chính nếu có
        google_sec = data.get("google") if isinstance(data.get("google"), dict) else {}
        services_sec = google_sec.get("services") if isinstance(google_sec.get("services"), dict) else {}
        svc_email = str(services_sec.get("last_username") or services_sec.get("username") or "").strip().lower()
        if svc_email and "@" in svc_email:
            raw_entries.append((svc_email, ""))

        # account_info chứa danh sách TẤT CẢ các tài khoản Google đang có trong Profile (AccountTrackerService / Dice)
        account_info = data.get("account_info")
        if isinstance(account_info, list):
            for item in account_info:
                if not isinstance(item, dict):
                    continue
                em = str(item.get("email") or "").strip().lower()
                fn = str(item.get("full_name") or item.get("given_name") or "").strip()
                if em and "@" in em:
                    raw_entries.append((em, fn))

    # Khử trùng lặp theo canonical Google email, giữ nguyên thứ tự ưu tiên (Mail chính đứng đầu)
    deduped: List[ProfileAccountEntry] = []
    seen_canon: Dict[str, int] = {}

    for em, fn in raw_entries:
        canon = canonicalize_google_email(em)
        if canon in seen_canon:
            idx = seen_canon[canon]
            if fn and not deduped[idx].full_name:
                deduped[idx].full_name = fn
            continue
        pos = len(deduped)
        seen_canon[canon] = pos
        deduped.append(
            ProfileAccountEntry(
                email=em,
                full_name=fn,
                is_primary=(pos == 0),
                index_hint=pos,
            )
        )

    return display_name, deduped


def _scan_single_user_data_dir(user_data_path: Path) -> List[ChromeProfileInfo]:
    """Quét toàn bộ Profile và các mail con bên trong một thư mục User Data."""
    is_default_ud = is_default_chrome_data_dir(user_data_path)
    local_state = _read_json_shared(user_data_path / "Local State")
    info_cache: Dict[str, dict] = {}
    if isinstance(local_state.get("profile"), dict):
        raw_cache = local_state["profile"].get("info_cache")
        if isinstance(raw_cache, dict):
            info_cache = raw_cache

    discovered_dirs = set(info_cache.keys())

    try:
        for child in user_data_path.iterdir():
            if not child.is_dir():
                continue
            name = child.name
            if name in ("System Profile", "Guest Profile", "Snapshots", "Crashpad", "ShaderCache", "GrShaderCache"):
                continue
            if name == "Default" or name.startswith("Profile ") or (child / "Preferences").is_file():
                discovered_dirs.add(name)
    except OSError:
        pass

    profiles: List[ChromeProfileInfo] = []
    for prof_dir in sorted(discovered_dirs, key=_natural_profile_sort_key):
        prof_path = user_data_path / prof_dir
        if not prof_path.is_dir():
            continue

        meta = info_cache.get(prof_dir) if isinstance(info_cache.get(prof_dir), dict) else {}
        ls_name = str(meta.get("name") or "").strip()
        ls_email = str(meta.get("user_name") or "").strip().lower()
        ls_gaia = str(meta.get("gaia_name") or meta.get("gaia_given_name") or "").strip()

        pref_name, accounts = _extract_accounts_from_preferences(
            prof_path / "Preferences",
            primary_email_hint=ls_email,
            primary_gaia_hint=ls_gaia,
        )

        display_name = ls_name or pref_name or prof_dir
        primary_email = accounts[0].email if accounts else ls_email
        primary_gaia = (accounts[0].full_name if accounts else "") or ls_gaia

        profiles.append(
            ChromeProfileInfo(
                user_data_dir=str(user_data_path),
                profile_dir=prof_dir,
                display_name=display_name,
                email=primary_email,
                gaia_name=primary_gaia,
                is_default_user_data=is_default_ud,
                known_accounts=accounts,
            )
        )

    return profiles


def scan_chrome_profiles(root_dir: str | Path) -> List[ChromeProfileInfo]:
    """
    Quét danh sách Profile Chrome (và các mail con trong từng Profile) từ thư mục gốc được chọn.
    """
    base = Path(root_dir)
    if not base.is_dir():
        return []

    if (base / "Local State").is_file() or (base / "Default" / "Preferences").is_file():
        return _scan_single_user_data_dir(base)

    if (base / "Preferences").is_file() and base.parent.is_dir():
        parent_profiles = _scan_single_user_data_dir(base.parent)
        matched = [p for p in parent_profiles if p.profile_dir == base.name]
        if matched:
            return matched

    collected: List[ChromeProfileInfo] = []
    try:
        subdirs = sorted([d for d in base.iterdir() if d.is_dir()], key=lambda d: d.name.lower())
    except OSError:
        return []

    for sub in subdirs:
        if (sub / "Local State").is_file() or (sub / "Default" / "Preferences").is_file():
            sub_profiles = _scan_single_user_data_dir(sub)
            for sp in sub_profiles:
                if sp.profile_dir == "Default" and sp.display_name in ("Default", "Person 1", "Người 1"):
                    sp.display_name = sub.name
                else:
                    sp.display_name = f"{sub.name} - {sp.display_name}"
                collected.append(sp)

    return collected


def _is_tcp_port_open(host: str, port: int, timeout: float = 0.6) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def read_devtools_active_port(user_data_dir: str | Path) -> Tuple[bool, Optional[str], str]:
    """Đọc tệp `DevToolsActivePort` trong thư mục User Data để lấy địa chỉ WebSocket CDP đã xác thực."""
    port_file = Path(user_data_dir) / "DevToolsActivePort"
    if not port_file.is_file():
        return (
            False,
            None,
            "Chưa bật cổng kết nối Chrome (chưa có DevToolsActivePort).",
        )

    try:
        if port_file.stat().st_size > 4096:
            return False, None, "Tệp DevToolsActivePort vượt quá kích thước an toàn."
        lines = [ln.strip() for ln in port_file.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        if len(lines) < 2:
            return False, None, "Tệp DevToolsActivePort không hợp lệ."
        port = int(lines[0])
        if not (1 <= port <= 65535):
            return False, None, "Cổng DevToolsActivePort nằm ngoài phạm vi hợp lệ."
        ws_path = lines[1]
        if not ws_path.startswith("/"):
            ws_path = "/" + ws_path
        ws_url = validate_cdp_ws_url(f"ws://127.0.0.1:{port}{ws_path}")
    except Exception as exc:
        return False, None, f"Không đọc được DevToolsActivePort: {exc}"

    if not _is_tcp_port_open("127.0.0.1", port):
        return (
            False,
            None,
            f"Cổng Chrome {port} hiện đã đóng (Chrome chưa mở hoặc chưa bật lại Remote Debugging).",
        )

    return True, ws_url, f"Sẵn sàng kết nối Chrome (cổng {port})"


def open_profile_in_chrome(
    profile: ChromeProfileInfo,
    url: str = GOOGLE_ONE_HOME_URL,
    email: str = "",
    chrome_exe: Optional[str] = None,
) -> None:
    """Mở trực tiếp một Profile Chrome đúng vào tài khoản email chỉ định (đã xác thực tham số và URL đích)."""
    exe = chrome_exe or find_chrome_executable()
    if not exe or not Path(exe).is_file():
        raise FileNotFoundError("Không tìm thấy Google Chrome (chrome.exe) trên máy.")

    safe_prof_dir = validate_profile_dir_name(profile.profile_dir)
    target_url = build_google_one_url_for_account(url, email=email)
    if not is_trusted_google_url(target_url):
        raise ValueError("URL đích không thuộc tên miền Google hợp lệ.")

    cmd = [exe]
    if not profile.is_default_user_data:
        safe_ud = validate_user_data_path(profile.user_data_dir)
        cmd.append(f"--user-data-dir={safe_ud}")
    cmd.append(f"--profile-directory={safe_prof_dir}")
    cmd.append(target_url)
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
