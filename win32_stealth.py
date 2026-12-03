"""
Tiện ích Win32 giúp chạy ẩn cửa sổ Chrome nền trên Windows:
  - Khóa chống cướp quyền cửa sổ tiền cảnh (LockSetForegroundWindow)
  - Đẩy cửa sổ phụ ra ngoài màn hình (-32000, -32000), độ trong suốt 0% (vô hình),
    ẩn khỏi thanh Taskbar (WS_EX_TOOLWINDOW) và không kích hoạt chuột/bàn phím (WS_EX_NOACTIVATE).
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import subprocess
import sys
import time
from typing import Optional, Set

IS_WINDOWS = sys.platform == "win32"

# Hằng số Win32
SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
SW_SHOWMINNOACTIVE = 7

GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
LWA_ALPHA = 0x00000002

HWND_BOTTOM = 1
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020

LSFW_LOCK = 1
LSFW_UNLOCK = 2


def build_stealth_startupinfo(completely_hidden: bool = False) -> subprocess.STARTUPINFO:
    """Tạo STARTUPINFO ngăn cửa sổ mới chiếm quyền điều khiển chuột/bàn phím."""
    si = subprocess.STARTUPINFO()
    if IS_WINDOWS:
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = SW_HIDE if completely_hidden else SW_SHOWNOACTIVATE
    return si


def get_foreground_hwnd() -> int:
    if not IS_WINDOWS:
        return 0
    try:
        return int(ctypes.windll.user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


def lock_foreground_window(lock: bool = True) -> None:
    """Khóa / mở khóa quyền tự động nhảy lên tiền cảnh của các tiến trình con trên Windows."""
    if not IS_WINDOWS:
        return
    try:
        ctypes.windll.user32.LockSetForegroundWindow(LSFW_LOCK if lock else LSFW_UNLOCK)
    except Exception:
        pass


def get_visible_chrome_hwnds() -> Set[int]:
    """Liệt kê tập hợp các HWND cửa sổ Chrome (`Chrome_WidgetWin_1`) đang hiển thị."""
    if not IS_WINDOWS:
        return set()

    user32 = ctypes.windll.user32
    hwnds: Set[int] = set()

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        try:
            if user32.IsWindowVisible(hwnd):
                cls_buf = ctypes.create_unicode_buffer(64)
                user32.GetClassNameW(hwnd, cls_buf, 64)
                if cls_buf.value == "Chrome_WidgetWin_1":
                    hwnds.add(int(hwnd))
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(_enum_cb, 0)
    except Exception:
        pass
    return hwnds


def cloak_hwnd(hwnd: int, saved_fg_hwnd: int = 0) -> None:
    """
    Biến một cửa sổ Chrome vừa tạo thành cửa sổ nền vô hình hoàn toàn:
      - Độ mờ Alpha = 0 (trong suốt 100%)
      - Gỡ khỏi thanh Taskbar (WS_EX_TOOLWINDOW & ~WS_EX_APPWINDOW)
      - Không nhận focus (WS_EX_NOACTIVATE) và nằm ở tọa độ (-32000, -32000) với kích thước 1100x800
        để engine trình duyệt vẫn render đầy đủ bố cục DOM không bị bóp nghẹt.
    """
    if not IS_WINDOWS or not hwnd:
        return
    try:
        user32 = ctypes.windll.user32
        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        new_style = (ex_style | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_LAYERED) & ~WS_EX_APPWINDOW
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_style)
        user32.SetLayeredWindowAttributes(hwnd, 0, 0, LWA_ALPHA)
        user32.SetWindowPos(
            hwnd,
            HWND_BOTTOM,
            -32000,
            -32000,
            1100,
            800,
            SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )

        # Nếu trong tích tắc đầu tiên cửa sổ lỡ nhận focus, trả lại ngay focus cho cửa sổ người dùng đang dùng
        if saved_fg_hwnd and saved_fg_hwnd != hwnd and user32.IsWindow(saved_fg_hwnd):
            cur_fg = int(user32.GetForegroundWindow() or 0)
            if cur_fg == hwnd:
                user32.SetForegroundWindow(saved_fg_hwnd)
    except Exception:
        pass


def catch_and_cloak_new_chrome_window(
    before_hwnds: Set[int],
    saved_fg_hwnd: int = 0,
    watch_duration_sec: float = 2.0,
) -> Optional[int]:
    """Theo dõi cực nhanh (chu kỳ 12ms) ngay sau khi gọi chrome.exe để tàng hình cửa sổ mới tức thì."""
    if not IS_WINDOWS:
        return None

    deadline = time.monotonic() + watch_duration_sec
    cloaked_hwnd: Optional[int] = None

    while time.monotonic() < deadline:
        current = get_visible_chrome_hwnds()
        diff = current - before_hwnds
        if diff:
            for h in diff:
                cloak_hwnd(h, saved_fg_hwnd=saved_fg_hwnd)
                cloaked_hwnd = h
            return cloaked_hwnd
        time.sleep(0.012)

    return None
