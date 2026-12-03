"""
Moonikent - Check Google One Plan
Ứng dụng Desktop (Tkinter GUI + CLI) quét nhiều Profile Chrome VÀ toàn bộ các mail con bên trong,
chạy ẩn hoàn toàn không chiếm chuột & màn hình, kiểm tra https://one.google.com/home?g1_landing_page=1:
  - Kết quả trả về: Gói AI hiện tại & Gói bộ nhớ.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import ctypes
from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
import subprocess
import sys
import threading
import webbrowser
from typing import Any, Callable, Dict, List, Optional

from cdp_engine import (
    ChromeConnectionError,
    RemoteDebuggingNotEnabledError,
    run_batch_check_async,
)
from chrome_profiles import (
    ChromeProfileInfo,
    GOOGLE_ONE_HOME_URL,
    ProfileAccountEntry,
    find_chrome_executable,
    get_default_chrome_user_data_dir,
    is_default_chrome_data_dir,
    open_profile_in_chrome,
    read_devtools_active_port,
    scan_chrome_profiles,
)
from one_parser import DiscoveredSessionAccount, GoogleOneCheckResult
from security_utils import sanitize_csv_cell

REMOTE_DEBUG_URL = "chrome://inspect/#remote-debugging"

# Bảng token màu chuẩn hóa theo hệ thống thiết kế UI/UX Pro Max (Swiss / SaaS Data-Dense Dashboard)
THEME = {
    "bg_canvas": "#F8FAFC",
    "bg_surface": "#FFFFFF",
    "bg_subtle": "#F1F5F9",
    "bg_hover": "#E2E8F0",
    "border": "#E2E8F0",
    "border_strong": "#CBD5E1",
    "text_primary": "#0F172A",
    "text_secondary": "#475569",
    "text_muted": "#64748B",
    "primary": "#2563EB",
    "primary_hover": "#1D4ED8",
    "primary_soft": "#EFF6FF",
    "cta": "#16A34A",
    "cta_hover": "#15803D",
    "danger": "#DC2626",
    "danger_hover": "#B91C1C",
    "badge_ok_bg": "#DCFCE7",
    "badge_ok_fg": "#166534",
    "badge_ok_bd": "#BBF7D0",
    "badge_warn_bg": "#FEF3C7",
    "badge_warn_fg": "#92400E",
    "badge_warn_bd": "#FDE68A",
    "badge_info_bg": "#DBEAFE",
    "badge_info_fg": "#1E40AF",
    "badge_info_bd": "#BFDBFE",
    "sel_bg": "#DBEAFE",
    "sel_fg": "#1E3A8A",
    # Ngữ nghĩa từng dòng kết quả trên bảng
    "row_ai_bg": "#ECFDF5",
    "row_ai_fg": "#065F46",
    "row_storage_bg": "#EFF6FF",
    "row_storage_fg": "#1E40AF",
    "row_free_bg": "#FFFFFF",
    "row_free_fg": "#1E293B",
    "row_out_bg": "#FFFBEB",
    "row_out_fg": "#92400E",
    "row_err_bg": "#FEF2F2",
    "row_err_fg": "#991B1B",
    "row_check_bg": "#EEF2FF",
    "row_check_fg": "#3730A3",
    "row_sub_bg": "#F8FAFC",
    "row_sub_fg": "#475569",
}


def resource_path(rel_path: str) -> Path:
    """Tìm đường dẫn tài nguyên (logo, icon...) kể cả khi chạy trong .exe --onefile."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        cand = Path(meipass) / rel_path
        if cand.exists():
            return cand
    return Path(__file__).resolve().parent / rel_path


@dataclass
class TableAccountRow:
    """Đại diện cho 1 dòng hiển thị trên bảng (1 tài khoản Mail chính hoặc Mail con thuộc 1 Profile)."""

    row_id: str
    profile: ChromeProfileInfo
    email: str
    role_label: str
    is_primary_row: bool


def format_storage_ratio(res: GoogleOneCheckResult) -> str:
    """Định dạng chuỗi 'Bộ nhớ (đã dùng/ tổng)' rõ ràng cho xuất CSV."""
    used = (res.used_storage or "").strip()
    total = (res.total_storage or "").strip()
    if used and total:
        return f"{used} / {total}"
    if total:
        return f"— / {total}"
    return res.storage_plan or "—"


def build_csv_export_rows(
    rows: List[TableAccountRow],
    results_by_row_id: Dict[str, GoogleOneCheckResult],
) -> List[Dict[str, str]]:
    """Tạo danh sách dòng xuất CSV đúng 4 trường yêu cầu và chống CSV Formula Injection."""
    exported: List[Dict[str, str]] = []
    for r in rows:
        res = results_by_row_id.get(r.row_id)
        if not res:
            continue
        exported.append(
            {
                "Email": sanitize_csv_cell(res.email or r.email or "—"),
                "Gói hiện tại": sanitize_csv_cell(res.ai_plan or "—"),
                "Bộ nhớ (đã dùng/ tổng)": sanitize_csv_cell(format_storage_ratio(res)),
                "Trạng thái": sanitize_csv_cell(res.status or "—"),
            }
        )
    return exported


def _enable_windows_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


# ==============================================================================
# CHẾ ĐỘ DÒNG LỆNH (CLI)
# ==============================================================================


def run_cli(args: argparse.Namespace) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    root_dir = Path(args.user_data_dir) if args.user_data_dir else get_default_chrome_user_data_dir()
    profiles = scan_chrome_profiles(root_dir)

    if not profiles:
        print(f"Không tìm thấy Profile Chrome nào trong: {root_dir}", file=sys.stderr)
        return 1

    if args.list_profiles:
        total_mails = sum(max(1, len(p.known_accounts)) for p in profiles)
        print(f"Thư mục gốc: {root_dir}")
        print(f"Tìm thấy {len(profiles)} Profile Chrome ({total_mails} tài khoản mail ghi nhận trên đĩa):\n")
        for i, p in enumerate(profiles, 1):
            print(f"[{i}] {p.profile_dir} - {p.display_name}")
            if not p.known_accounts:
                print("     └─ (Chưa có thông tin email lưu sẵn)")
            else:
                for acc in p.known_accounts:
                    print(f"     ├─ {acc.role_label:<20} : {acc.email}")
        return 0

    selected = profiles
    if args.profiles:
        wanted = {x.strip().lower() for x in args.profiles.split(",") if x.strip()}
        selected = [
            p for p in profiles
            if p.profile_dir.lower() in wanted
            or p.display_name.lower() in wanted
            or any(a.email.lower() in wanted for a in p.known_accounts)
        ]
        if not selected:
            print(f"Không có Profile nào khớp với bộ lọc: {args.profiles}", file=sys.stderr)
            return 1

    mode_txt = "CHẠY ẨN" if not args.show_window else "HIỆN CỬA SỔ"
    sub_txt = "Quét cả mail con" if not args.primary_only else "Chỉ mail chính"
    print(f"Bắt đầu kiểm tra {len(selected)} Profile [{mode_txt} | {sub_txt}]...\n")

    def _on_done(prof: ChromeProfileInfo, res: GoogleOneCheckResult) -> None:
        print(
            f"  • [{prof.profile_dir} - {prof.display_name}] {res.account_role}: {res.email}\n"
            f"      ├─ Gói AI hiện tại : {res.ai_plan}\n"
            f"      └─ Gói bộ nhớ      : {res.storage_plan}"
        )

    try:
        safe_concurrency = max(1, min(4, int(args.concurrency)))
        safe_timeout = max(5.0, min(120.0, float(args.timeout)))
        results = asyncio.run(
            run_batch_check_async(
                profiles=selected,
                concurrency=safe_concurrency,
                timeout_sec=safe_timeout,
                silent_mode=not args.show_window,
                scan_sub_emails=not args.primary_only,
                auto_close_tab=not args.keep_tabs,
                on_status=lambda msg: print(f"  {msg}"),
                on_account_done=_on_done,
            )
        )
    except RemoteDebuggingNotEnabledError as exc:
        print(
            f"\n{exc}\n"
            f"Cách bật nhanh (1 lần) cho Chrome 136+:\n"
            f"  1. Mở Google Chrome, dán địa chỉ: {REMOTE_DEBUG_URL}\n"
            f"  2. Tích chọn 'Allow remote debugging for this browser instance'\n"
            f"  3. Chạy lại lệnh và nhấn 'Allow' trên hộp thoại của Chrome.",
            file=sys.stderr,
        )
        return 2
    except ChromeConnectionError as exc:
        print(f"\nLỗi kết nối Chrome: {exc}", file=sys.stderr)
        return 2

    if args.output:
        out_path = Path(args.output)
        payload = [r.to_dict() for r in results]
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nĐã lưu báo cáo JSON tại: {out_path.resolve()}")

    return 0


# ==============================================================================
# CHẾ ĐỘ GIAO DIỆN DESKTOP (UI/UX PRO MAX DESIGN SYSTEM)
# ==============================================================================


def run_gui(self_test: bool = False) -> None:
    _enable_windows_dpi_awareness()

    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title("Moonikent - Check Google One Plan")
    root.geometry("1340x810")
    root.minsize(1080, 660)
    root.configure(bg=THEME["bg_canvas"])

    # Nạp bộ icon vector PNG sắc nét (không dùng emoji làm icon UI theo chuẩn UI/UX Pro Max)
    icons: Dict[str, Any] = {}
    for icon_name in (
        "play_white",
        "stop_white",
        "zap",
        "globe",
        "refresh",
        "folder",
        "home",
        "search",
        "check_box",
        "uncheck_box",
        "dot_green",
        "dot_amber",
        "dot_blue",
        "copy",
        "download",
        "chk_on",
        "chk_off",
    ):
        p = resource_path(f"assets/icons/{icon_name}.png")
        if p.is_file():
            try:
                icons[icon_name] = tk.PhotoImage(file=str(p))
            except Exception:
                pass

    logo_photo_ref = None
    try:
        ico_path = resource_path("assets/logo.ico")
        if ico_path.is_file():
            root.iconbitmap(default=str(ico_path))
    except Exception:
        pass
    try:
        png_path = resource_path("assets/logo_44.png")
        if png_path.is_file():
            logo_photo_ref = tk.PhotoImage(file=str(png_path))
            root.iconphoto(True, logo_photo_ref)
    except Exception:
        logo_photo_ref = None

    # Cấu hình ttk clam với phong cách phẳng tối giản (Minimalist Swiss / SaaS)
    style = ttk.Style(root)
    if "clam" in style.theme_names():
        style.theme_use("clam")
    elif "vista" in style.theme_names():
        style.theme_use("vista")

    font_family = "Segoe UI"
    style.configure("TFrame", background=THEME["bg_canvas"])
    style.configure("Surface.TFrame", background=THEME["bg_surface"])
    style.configure(
        "TCheckbutton",
        background=THEME["bg_surface"],
        foreground=THEME["text_primary"],
        font=(font_family, 9),
    )
    style.map(
        "TCheckbutton",
        background=[("active", THEME["bg_surface"])],
    )
    style.configure(
        "TEntry",
        fieldbackground=THEME["bg_surface"],
        foreground=THEME["text_primary"],
        bordercolor=THEME["border_strong"],
        lightcolor=THEME["border"],
        darkcolor=THEME["border"],
        padding=(8, 5),
    )
    style.map(
        "TEntry",
        bordercolor=[("focus", THEME["primary"])],
    )
    style.configure(
        "TSpinbox",
        fieldbackground=THEME["bg_surface"],
        foreground=THEME["text_primary"],
        bordercolor=THEME["border_strong"],
        arrowsize=12,
        padding=(4, 4),
    )
    style.configure(
        "Modern.Horizontal.TProgressbar",
        troughcolor=THEME["bg_subtle"],
        background=THEME["primary"],
        bordercolor=THEME["border"],
        lightcolor=THEME["primary"],
        darkcolor=THEME["primary"],
        thickness=8,
    )
    style.configure(
        "Modern.Treeview",
        background=THEME["bg_surface"],
        fieldbackground=THEME["bg_surface"],
        foreground=THEME["text_primary"],
        borderwidth=0,
        rowheight=36,
        font=(font_family, 9),
    )
    style.configure(
        "Modern.Treeview.Heading",
        background=THEME["bg_subtle"],
        foreground=THEME["text_secondary"],
        bordercolor=THEME["border"],
        relief="flat",
        font=(font_family, 9, "bold"),
        padding=(10, 8),
    )
    style.map(
        "Modern.Treeview.Heading",
        background=[("active", THEME["bg_hover"])],
    )
    style.map(
        "Modern.Treeview",
        background=[("selected", THEME["sel_bg"])],
        foreground=[("selected", THEME["sel_fg"])],
    )

    def make_button(
        parent: tk.Widget,
        text: str,
        command: Callable[[], None],
        variant: str = "secondary",
        icon_key: Optional[str] = None,
        padx: int = 12,
        pady: int = 6,
    ) -> tk.Button:
        """Tạo nút bấm chuẩn Design System: có trạng thái hover, con trỏ hand2, viền rõ và focus ring."""
        if variant == "cta":
            bg, hover_bg, fg, bd_color = THEME["cta"], THEME["cta_hover"], "#FFFFFF", THEME["cta"]
        elif variant == "primary":
            bg, hover_bg, fg, bd_color = THEME["primary"], THEME["primary_hover"], "#FFFFFF", THEME["primary"]
        elif variant == "danger":
            bg, hover_bg, fg, bd_color = THEME["danger"], THEME["danger_hover"], "#FFFFFF", THEME["danger"]
        else:
            bg, hover_bg, fg, bd_color = THEME["bg_surface"], THEME["bg_subtle"], THEME["text_primary"], THEME["border_strong"]

        img = icons.get(icon_key) if icon_key else None
        btn = tk.Button(
            parent,
            text=f" {text}" if img else text,
            image=img,
            compound="left" if img else "none",
            command=command,
            bg=bg,
            fg=fg,
            activebackground=hover_bg,
            activeforeground=fg,
            disabledforeground="#94A3B8" if variant == "secondary" else "#E2E8F0",
            font=(font_family, 9, "bold" if variant != "secondary" else "normal"),
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=bd_color,
            highlightcolor=THEME["primary"],
            padx=padx,
            pady=pady,
            cursor="hand2",
            takefocus=True,
        )
        if img:
            btn.image = img

        def _on_enter(_e: tk.Event) -> None:
            if str(btn.cget("state")) != "disabled":
                btn.configure(bg=hover_bg)

        def _on_leave(_e: tk.Event) -> None:
            btn.configure(bg=bg)

        btn.bind("<Enter>", _on_enter)
        btn.bind("<Leave>", _on_leave)
        return btn

    def make_check_toggle(
        parent: tk.Widget,
        text: str,
        variable: tk.BooleanVar,
        command: Optional[Callable[[], None]] = None,
    ) -> tk.Frame:
        """Checkbox tùy chỉnh dùng icon dấu tích 'v' màu xanh lá (thay thế hoàn toàn dấu 'x' của ttk clam)."""
        wrap = tk.Frame(
            parent,
            bg=THEME["bg_surface"],
            padx=6,
            pady=4,
            cursor="hand2",
            takefocus=True,
            highlightthickness=1,
            highlightbackground=THEME["bg_surface"],
            highlightcolor=THEME["primary"],
        )
        icon_lbl = tk.Label(wrap, bg=THEME["bg_surface"], cursor="hand2")
        icon_lbl.pack(side="left", padx=(0, 6))
        text_lbl = tk.Label(
            wrap,
            text=text,
            font=(font_family, 9),
            bg=THEME["bg_surface"],
            fg=THEME["text_primary"],
            cursor="hand2",
        )
        text_lbl.pack(side="left")

        def _sync_visual(*_args: Any) -> None:
            checked = bool(variable.get())
            img = icons.get("chk_on" if checked else "chk_off")
            if img is not None:
                icon_lbl.configure(image=img, text="")
                icon_lbl.image = img
            else:
                icon_lbl.configure(
                    text="✔" if checked else "☐",
                    fg=THEME["cta"] if checked else THEME["text_muted"],
                    font=(font_family, 10, "bold"),
                )

        def _toggle(_e: Optional[tk.Event] = None) -> None:
            variable.set(not bool(variable.get()))
            _sync_visual()
            if command:
                command()

        def _hover_in(_e: tk.Event) -> None:
            wrap.configure(bg=THEME["bg_subtle"], highlightbackground=THEME["border"])
            icon_lbl.configure(bg=THEME["bg_subtle"])
            text_lbl.configure(bg=THEME["bg_subtle"])

        def _hover_out(_e: tk.Event) -> None:
            wrap.configure(bg=THEME["bg_surface"], highlightbackground=THEME["bg_surface"])
            icon_lbl.configure(bg=THEME["bg_surface"])
            text_lbl.configure(bg=THEME["bg_surface"])

        for w in (wrap, icon_lbl, text_lbl):
            w.bind("<Button-1>", _toggle)
            w.bind("<Enter>", _hover_in)
            w.bind("<Leave>", _hover_out)
        wrap.bind("<space>", _toggle)
        variable.trace_add("write", _sync_visual)
        _sync_visual()
        return wrap

    # Biến trạng thái ứng dụng
    current_root_dir = tk.StringVar(value=str(get_default_chrome_user_data_dir()))
    search_query_var = tk.StringVar(value="")
    concurrency_var = tk.IntVar(value=1)
    timeout_var = tk.IntVar(value=25)
    silent_mode_var = tk.BooleanVar(value=True)
    scan_sub_mails_var = tk.BooleanVar(value=True)
    auto_close_var = tk.BooleanVar(value=True)
    status_var = tk.StringVar(value="Sẵn sàng kiểm tra. Chế độ chạy ẩn và quét mail con đang được bật.")

    all_profiles: List[ChromeProfileInfo] = []
    selected_profile_keys: set[str] = set()
    table_rows: List[TableAccountRow] = []
    row_by_id: Dict[str, TableAccountRow] = {}
    results_by_row_id: Dict[str, GoogleOneCheckResult] = {}
    running_row_state: Dict[str, str] = {}

    is_checking = False
    stop_event = threading.Event()

    # Khung chứa chính theo lưới 8px (margin ngoài 20px, khoảng cách dọc 12px)
    shell = tk.Frame(root, bg=THEME["bg_canvas"], padx=20, pady=16)
    shell.pack(fill="both", expand=True)

    # ------------------------------------------------------------------
    # 1. HEADER BAR (Logo + Tên ứng dụng + Huy hiệu trạng thái + Tác vụ nhanh)
    # ------------------------------------------------------------------
    header = tk.Frame(shell, bg=THEME["bg_canvas"])
    header.pack(fill="x", pady=(0, 14))

    brand_box = tk.Frame(header, bg=THEME["bg_canvas"])
    brand_box.pack(side="left", fill="x", expand=True)

    if logo_photo_ref is not None:
        logo_lbl = tk.Label(brand_box, image=logo_photo_ref, bg=THEME["bg_canvas"])
        logo_lbl.image = logo_photo_ref
        logo_lbl.pack(side="left", padx=(0, 14))

    title_stack = tk.Frame(brand_box, bg=THEME["bg_canvas"])
    title_stack.pack(side="left", fill="x", expand=True)

    tk.Label(
        title_stack,
        text="Moonikent - Check Google One Plan",
        font=(font_family, 16, "bold"),
        bg=THEME["bg_canvas"],
        fg=THEME["text_primary"],
        anchor="w",
    ).pack(anchor="w")
    tk.Label(
        title_stack,
        text="Kiểm tra Gói AI hiện tại & Gói bộ nhớ trên nhiều Profile Chrome và Mail con (chạy ẩn không chiếm chuột)",
        font=(font_family, 9),
        bg=THEME["bg_canvas"],
        fg=THEME["text_secondary"],
        anchor="w",
    ).pack(anchor="w", pady=(2, 0))

    meta_row = tk.Frame(title_stack, bg=THEME["bg_canvas"])
    meta_row.pack(anchor="w", pady=(4, 0))

    tk.Label(
        meta_row,
        text="Author: ",
        font=(font_family, 9, "bold"),
        bg=THEME["bg_canvas"],
        fg=THEME["text_secondary"],
    ).pack(side="left")

    author_blink_lbl = tk.Label(
        meta_row,
        text="Moonikent",
        font=(font_family, 9, "bold"),
        bg=THEME["bg_canvas"],
        fg=THEME["primary"],
    )
    author_blink_lbl.pack(side="left")

    tk.Label(
        meta_row,
        text="   •   Hỗ trợ: ",
        font=(font_family, 9),
        bg=THEME["bg_canvas"],
        fg=THEME["text_muted"],
    ).pack(side="left")

    support_url = "https://t.me/huynn1605"
    support_link_lbl = tk.Label(
        meta_row,
        text=support_url,
        font=(font_family, 9, "underline"),
        bg=THEME["bg_canvas"],
        fg=THEME["primary"],
        cursor="hand2",
    )
    support_link_lbl.pack(side="left")
    support_link_lbl.bind("<Button-1>", lambda _e: webbrowser.open(support_url))
    support_link_lbl.bind("<Enter>", lambda _e: support_link_lbl.configure(fg=THEME["primary_hover"]))
    support_link_lbl.bind("<Leave>", lambda _e: support_link_lbl.configure(fg=THEME["primary"]))

    # Hiệu ứng chữ Author: Moonikent nhấp nháy nổi bật
    blink_palette = ("#2563EB", "#16A34A", "#7C3AED", "#EA580C", "#0F172A")
    blink_idx = 0

    def _animate_author_blink() -> None:
        nonlocal blink_idx
        if not root.winfo_exists():
            return
        blink_idx = (blink_idx + 1) % len(blink_palette)
        author_blink_lbl.configure(fg=blink_palette[blink_idx])
        root.after(420, _animate_author_blink)

    root.after(420, _animate_author_blink)

    header_actions = tk.Frame(header, bg=THEME["bg_canvas"])
    header_actions.pack(side="right", anchor="center")

    # Huy hiệu trạng thái kết nối Chrome
    cdp_pill = tk.Frame(
        header_actions,
        bg=THEME["badge_info_bg"],
        highlightthickness=1,
        highlightbackground=THEME["badge_info_bd"],
        padx=10,
        pady=5,
    )
    cdp_pill.pack(side="left", padx=(0, 10))

    cdp_dot_lbl = tk.Label(cdp_pill, image=icons.get("dot_blue"), bg=THEME["badge_info_bg"])
    cdp_dot_lbl.pack(side="left", padx=(0, 6))
    cdp_text_lbl = tk.Label(
        cdp_pill,
        text="Đang kiểm tra Chrome...",
        font=(font_family, 8, "bold"),
        bg=THEME["badge_info_bg"],
        fg=THEME["badge_info_fg"],
    )
    cdp_text_lbl.pack(side="left")

    def copy_to_clipboard(text: str) -> None:
        root.clipboard_clear()
        root.clipboard_append(text)
        root.update_idletasks()

    def open_chrome_for_setup() -> None:
        copy_to_clipboard(REMOTE_DEBUG_URL)
        exe = find_chrome_executable()
        if exe:
            try:
                subprocess.Popen(
                    [exe, "about:blank"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                )
            except Exception as exc:
                messagebox.showerror("Lỗi mở Chrome", str(exc), parent=root)
        else:
            messagebox.showwarning("Không tìm thấy Chrome", "Không tìm thấy chrome.exe trên máy.", parent=root)

    def show_enable_cdp_dialog(auto_start_callback: Optional[Callable[[], None]] = None) -> None:
        copy_to_clipboard(REMOTE_DEBUG_URL)

        dlg = tk.Toplevel(root)
        dlg.title("Thiết lập kết nối Chrome (Bật 1 lần)")
        dlg.geometry("640x400")
        dlg.resizable(False, False)
        dlg.transient(root)
        dlg.grab_set()
        dlg.configure(bg=THEME["bg_surface"])

        body = tk.Frame(dlg, bg=THEME["bg_surface"], padx=24, pady=20)
        body.pack(fill="both", expand=True)

        tk.Label(
            body,
            text="Bật cổng kết nối cục bộ cho Chrome 136+",
            font=(font_family, 13, "bold"),
            bg=THEME["bg_surface"],
            fg=THEME["text_primary"],
            anchor="w",
        ).pack(fill="x")
        tk.Label(
            body,
            text="Chỉ cần thực hiện 1 lần để phần mềm quét ngầm toàn bộ Profile và Mail con không chiếm chuột.",
            font=(font_family, 9),
            bg=THEME["bg_surface"],
            fg=THEME["text_secondary"],
            anchor="w",
        ).pack(fill="x", pady=(2, 14))

        steps_card = tk.Frame(
            body,
            bg=THEME["bg_canvas"],
            highlightthickness=1,
            highlightbackground=THEME["border"],
            padx=14,
            pady=12,
        )
        steps_card.pack(fill="x")

        step_items = [
            ("1", "Địa chỉ chrome://inspect/#remote-debugging đã được copy sẵn vào Clipboard."),
            ("2", "Mở Chrome, dán địa chỉ vào thanh URL (Ctrl + V) rồi nhấn Enter."),
            ("3", "Tích chọn 'Allow remote debugging for this browser instance' (và nhấn Allow nếu Chrome hỏi lần đầu)."),
        ]
        for num, desc in step_items:
            row_s = tk.Frame(steps_card, bg=THEME["bg_canvas"])
            row_s.pack(fill="x", pady=4)
            tk.Label(
                row_s,
                text=num,
                width=3,
                font=(font_family, 8, "bold"),
                bg=THEME["primary"],
                fg="#FFFFFF",
                pady=2,
            ).pack(side="left", padx=(0, 10))
            tk.Label(
                row_s,
                text=desc,
                font=(font_family, 9),
                bg=THEME["bg_canvas"],
                fg=THEME["text_primary"],
                anchor="w",
                wraplength=520,
                justify="left",
            ).pack(side="left", fill="x", expand=True)

        live_detect_var = tk.StringVar(value="Đang chờ xác nhận công tắc 'Allow remote debugging...' trên Chrome...")
        live_banner = tk.Frame(
            body,
            bg=THEME["badge_warn_bg"],
            highlightthickness=1,
            highlightbackground=THEME["badge_warn_bd"],
            padx=12,
            pady=9,
        )
        live_banner.pack(fill="x", pady=(14, 16))
        live_lbl = tk.Label(
            live_banner,
            textvariable=live_detect_var,
            font=(font_family, 9, "bold"),
            bg=THEME["badge_warn_bg"],
            fg=THEME["badge_warn_fg"],
            anchor="w",
        )
        live_lbl.pack(fill="x")

        btn_row = tk.Frame(body, bg=THEME["bg_surface"])
        btn_row.pack(fill="x")

        make_button(
            btn_row,
            "Mở Chrome & Copy URL",
            open_chrome_for_setup,
            variant="primary",
            icon_key="globe",
        ).pack(side="left")

        make_button(
            btn_row,
            "Copy lại địa chỉ",
            lambda: copy_to_clipboard(REMOTE_DEBUG_URL),
            variant="secondary",
            icon_key="copy",
        ).pack(side="left", padx=(8, 0))

        close_btn = make_button(btn_row, "Đóng", dlg.destroy, variant="secondary")
        close_btn.pack(side="right")

        def _poll_inside_dialog() -> None:
            if not dlg.winfo_exists():
                return
            ready, _, msg = read_devtools_active_port(current_root_dir.get())
            refresh_cdp_badge()
            if ready:
                live_detect_var.set(f"Kết nối thành công: {msg}")
                live_banner.configure(bg=THEME["badge_ok_bg"], highlightbackground=THEME["badge_ok_bd"])
                live_lbl.configure(bg=THEME["badge_ok_bg"], fg=THEME["badge_ok_fg"])
                if auto_start_callback:
                    dlg.after(650, lambda: (dlg.destroy(), auto_start_callback()) if dlg.winfo_exists() else None)
                    return
                close_btn.configure(text="Hoàn tất")
            dlg.after(700, _poll_inside_dialog)

        _poll_inside_dialog()

    make_button(
        header_actions,
        "Bật kết nối Chrome",
        lambda: show_enable_cdp_dialog(None),
        variant="secondary",
        icon_key="zap",
    ).pack(side="left", padx=(0, 8))

    make_button(
        header_actions,
        "Mở Google One",
        lambda: webbrowser.open(GOOGLE_ONE_HOME_URL),
        variant="secondary",
        icon_key="globe",
    ).pack(side="left")

    def refresh_cdp_badge() -> None:
        ud_path = current_root_dir.get().strip()
        if not is_default_chrome_data_dir(ud_path):
            cdp_pill.configure(bg=THEME["badge_info_bg"], highlightbackground=THEME["badge_info_bd"])
            cdp_dot_lbl.configure(image=icons.get("dot_blue"), bg=THEME["badge_info_bg"])
            cdp_text_lbl.configure(
                text="Chạy Headless tự động (Thư mục tùy chỉnh)",
                bg=THEME["badge_info_bg"],
                fg=THEME["badge_info_fg"],
            )
            return

        ready, _, _ = read_devtools_active_port(ud_path)
        if ready:
            cdp_pill.configure(bg=THEME["badge_ok_bg"], highlightbackground=THEME["badge_ok_bd"])
            cdp_dot_lbl.configure(image=icons.get("dot_green"), bg=THEME["badge_ok_bg"])
            cdp_text_lbl.configure(
                text="Chrome sẵn sàng kết nối ngầm",
                bg=THEME["badge_ok_bg"],
                fg=THEME["badge_ok_fg"],
            )
        else:
            cdp_pill.configure(bg=THEME["badge_warn_bg"], highlightbackground=THEME["badge_warn_bd"])
            cdp_dot_lbl.configure(image=icons.get("dot_amber"), bg=THEME["badge_warn_bg"])
            cdp_text_lbl.configure(
                text="Cần bật kết nối Chrome (1 lần)",
                bg=THEME["badge_warn_bg"],
                fg=THEME["badge_warn_fg"],
            )

    # ------------------------------------------------------------------
    # 2. HÀNG TRÊN: 2 THẺ KPI + KHUNG CHỌN NGUỒN USER DATA CHROME
    # ------------------------------------------------------------------
    top_grid = tk.Frame(shell, bg=THEME["bg_canvas"])
    top_grid.pack(fill="x", pady=(0, 12))
    top_grid.columnconfigure(0, weight=2, uniform="top_blk")
    top_grid.columnconfigure(1, weight=2, uniform="top_blk")
    top_grid.columnconfigure(2, weight=6)

    def make_kpi_card(col: int, title: str, subtitle: str, accent: str) -> tk.StringVar:
        card = tk.Frame(
            top_grid,
            bg=THEME["bg_surface"],
            highlightthickness=1,
            highlightbackground=THEME["border"],
        )
        card.grid(row=0, column=col, sticky="nsew", padx=(0, 10))
        tk.Frame(card, bg=accent, height=3).pack(fill="x")
        inner = tk.Frame(card, bg=THEME["bg_surface"], padx=14, pady=10)
        inner.pack(fill="both", expand=True)
        tk.Label(
            inner,
            text=title,
            font=(font_family, 8, "bold"),
            bg=THEME["bg_surface"],
            fg=THEME["text_muted"],
            anchor="w",
        ).pack(fill="x")
        val_var = tk.StringVar(value="0")
        tk.Label(
            inner,
            textvariable=val_var,
            font=(font_family, 15, "bold"),
            bg=THEME["bg_surface"],
            fg=THEME["text_primary"],
            anchor="w",
        ).pack(fill="x", pady=(3, 1))
        tk.Label(
            inner,
            text=subtitle,
            font=(font_family, 8),
            bg=THEME["bg_surface"],
            fg=THEME["text_secondary"],
            anchor="w",
        ).pack(fill="x")
        return val_var

    stat_total_var = make_kpi_card(0, "PROFILE & TỔNG MAIL", "Ghi nhận trên thư mục Chrome", THEME["primary"])
    stat_checked_var = make_kpi_card(1, "MAIL ĐÃ KIỂM TRA", "Tiến độ phiên hiện tại", THEME["cta"])

    # Card nguồn thư mục User Data Chrome
    source_card = tk.Frame(
        top_grid,
        bg=THEME["bg_surface"],
        highlightthickness=1,
        highlightbackground=THEME["border"],
    )
    source_card.grid(row=0, column=2, sticky="nsew")
    tk.Frame(source_card, bg=THEME["border_strong"], height=3).pack(fill="x")
    source_inner = tk.Frame(source_card, bg=THEME["bg_surface"], padx=14, pady=10)
    source_inner.pack(fill="both", expand=True)

    tk.Label(
        source_inner,
        text="NGUỒN QUÉT CHROME USER DATA",
        font=(font_family, 8, "bold"),
        bg=THEME["bg_surface"],
        fg=THEME["text_muted"],
        anchor="w",
    ).pack(fill="x", pady=(0, 6))

    source_row = tk.Frame(source_inner, bg=THEME["bg_surface"])
    source_row.pack(fill="x")

    dir_entry = ttk.Entry(source_row, textvariable=current_root_dir, font=(font_family, 9))
    dir_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))

    def choose_custom_dir() -> None:
        chosen = filedialog.askdirectory(
            title="Chọn thư mục Chrome User Data hoặc thư mục chứa các Profile Chrome",
            initialdir=current_root_dir.get(),
        )
        if chosen:
            current_root_dir.set(chosen)
            reload_profiles()

    def reset_default_dir() -> None:
        current_root_dir.set(str(get_default_chrome_user_data_dir()))
        reload_profiles()

    make_button(source_row, "Quét lại", lambda: reload_profiles(), icon_key="refresh", padx=10, pady=5).pack(
        side="left", padx=(0, 6)
    )
    make_button(source_row, "Chọn thư mục", choose_custom_dir, icon_key="folder", padx=10, pady=5).pack(
        side="left", padx=(0, 6)
    )
    make_button(source_row, "Mặc định", reset_default_dir, icon_key="home", padx=10, pady=5).pack(side="left")

    # ------------------------------------------------------------------
    # 3. THANH ĐIỀU KHIỂN HÀNH ĐỘNG & CẤU HÌNH CHẠY
    # ------------------------------------------------------------------
    ctrl_card = tk.Frame(
        shell,
        bg=THEME["bg_surface"],
        highlightthickness=1,
        highlightbackground=THEME["border"],
        padx=14,
        pady=12,
    )
    ctrl_card.pack(fill="x", pady=(0, 12))

    ctrl_top = tk.Frame(ctrl_card, bg=THEME["bg_surface"])
    ctrl_top.pack(fill="x")

    start_btn = make_button(
        ctrl_top,
        "Bắt đầu kiểm tra (Chạy ẩn)",
        lambda: start_batch_check(None),
        variant="cta",
        icon_key="play_white",
        padx=14,
        pady=7,
    )
    start_btn.pack(side="left")

    stop_btn = make_button(
        ctrl_top,
        "Dừng",
        lambda: stop_batch_check(),
        variant="danger",
        icon_key="stop_white",
        padx=12,
        pady=7,
    )
    stop_btn.configure(state="disabled")
    stop_btn.pack(side="left", padx=(8, 14))

    btn_select_all = make_button(
        ctrl_top,
        "Chọn tất cả",
        lambda: select_all_visible(True),
        icon_key="chk_on",
        padx=10,
        pady=6,
    )
    btn_select_all.pack(side="left")
    btn_unselect_all = make_button(
        ctrl_top,
        "Bỏ chọn",
        lambda: select_all_visible(False),
        icon_key="chk_off",
        padx=10,
        pady=6,
    )
    btn_unselect_all.pack(side="left", padx=(6, 0))

    def export_csv() -> None:
        csv_rows = build_csv_export_rows(table_rows, results_by_row_id)
        if not csv_rows:
            messagebox.showinfo("Chưa có kết quả", "Hãy kiểm tra ít nhất 1 tài khoản trước khi xuất file CSV.", parent=root)
            return
        default_name = f"google_one_plan_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        save_path = filedialog.asksaveasfilename(
            title="Xuất kết quả kiểm tra Google One (.csv)",
            defaultextension=".csv",
            initialfile=default_name,
            filetypes=[("CSV UTF-8 (Excel)", "*.csv")],
        )
        if not save_path:
            return
        fieldnames = ["Email", "Gói hiện tại", "Bộ nhớ (đã dùng/ tổng)", "Trạng thái"]
        with open(save_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(csv_rows)
        status_var.set(f"Đã xuất {len(csv_rows)} dòng ra file CSV: {Path(save_path).name}")
        messagebox.showinfo("Xuất CSV thành công", f"Đã lưu {len(csv_rows)} dòng kết quả tại:\n{save_path}", parent=root)

    btn_export_csv = make_button(
        ctrl_top,
        "Xuất CSV",
        export_csv,
        icon_key="download",
        padx=10,
        pady=6,
    )
    btn_export_csv.pack(side="left", padx=(10, 0))

    # Ô tìm kiếm nằm gọn ngay bên phải dòng điều khiển 1 kèm label "Tìm mail:"
    search_wrap = tk.Frame(
        ctrl_top,
        bg=THEME["bg_surface"],
        highlightthickness=1,
        highlightbackground=THEME["border_strong"],
        padx=8,
        pady=3,
    )
    search_wrap.pack(side="right")
    if icons.get("search"):
        tk.Label(search_wrap, image=icons["search"], bg=THEME["bg_surface"]).pack(side="left", padx=(0, 6))
    search_entry = tk.Entry(
        search_wrap,
        textvariable=search_query_var,
        font=(font_family, 9),
        bg=THEME["bg_surface"],
        fg=THEME["text_primary"],
        relief="flat",
        bd=0,
        width=26,
    )
    search_entry.pack(side="left")
    tk.Label(
        ctrl_top,
        text="Tìm mail:",
        font=(font_family, 9, "bold"),
        bg=THEME["bg_surface"],
        fg=THEME["text_secondary"],
    ).pack(side="right", padx=(10, 6))

    # Dòng 2: Tùy chọn chạy ẩn, quét mail con, luồng và timeout
    ctrl_bot = tk.Frame(ctrl_card, bg=THEME["bg_surface"])
    ctrl_bot.pack(fill="x", pady=(10, 0))

    def _on_toggle_silent() -> None:
        if silent_mode_var.get():
            start_btn.configure(text=" Bắt đầu kiểm tra (Chạy ẩn)")
        else:
            start_btn.configure(text=" Bắt đầu kiểm tra (Hiện tab)")

    def _on_toggle_sub_mails() -> None:
        rebuild_rows_from_profiles()
        refresh_table()

    chk_silent = make_check_toggle(
        ctrl_bot,
        text="Chạy ẩn (không chiếm chuột & màn hình)",
        variable=silent_mode_var,
        command=_on_toggle_silent,
    )
    chk_silent.pack(side="left", padx=(0, 12))

    chk_sub_mails = make_check_toggle(
        ctrl_bot,
        text="Quét cả các mail con trong Profile",
        variable=scan_sub_mails_var,
        command=_on_toggle_sub_mails,
    )
    chk_sub_mails.pack(side="left", padx=(0, 12))

    chk_auto_close = make_check_toggle(
        ctrl_bot,
        text="Tự đóng phiên sau khi quét",
        variable=auto_close_var,
    )
    chk_auto_close.pack(side="left")

    perf_box = tk.Frame(ctrl_bot, bg=THEME["bg_surface"])
    perf_box.pack(side="right")

    tk.Label(perf_box, text="Số luồng:", font=(font_family, 9), bg=THEME["bg_surface"], fg=THEME["text_secondary"]).pack(
        side="left"
    )
    ttk.Spinbox(perf_box, from_=1, to=3, width=4, textvariable=concurrency_var).pack(side="left", padx=(6, 14))

    tk.Label(perf_box, text="Timeout (giây):", font=(font_family, 9), bg=THEME["bg_surface"], fg=THEME["text_secondary"]).pack(
        side="left"
    )
    ttk.Spinbox(perf_box, from_=10, to=90, width=4, textvariable=timeout_var).pack(side="left", padx=(6, 0))

    # ------------------------------------------------------------------
    # 4. BẢNG DỮ LIỆU CHÍNH (DATA-DENSE TABLE)
    # ------------------------------------------------------------------
    table_card = tk.Frame(
        shell,
        bg=THEME["bg_surface"],
        highlightthickness=1,
        highlightbackground=THEME["border"],
    )
    table_card.pack(fill="both", expand=True, pady=(0, 10))

    columns = (
        "selected",
        "profile_dir",
        "profile_name",
        "account_role",
        "email",
        "ai_plan",
        "storage_plan",
        "status",
    )
    tree = ttk.Treeview(
        table_card,
        columns=columns,
        show="headings",
        selectmode="browse",
        style="Modern.Treeview",
    )

    tree.heading("selected", text="Chọn")
    tree.heading("profile_dir", text="Thư mục")
    tree.heading("profile_name", text="Tên Profile")
    tree.heading("account_role", text="Loại Tài Khoản")
    tree.heading("email", text="Email (Mail Chính & Mail Con)")
    tree.heading("ai_plan", text="Gói AI Hiện Tại")
    tree.heading("storage_plan", text="Gói Bộ Nhớ")
    tree.heading("status", text="Trạng Thái")

    tree.column("selected", width=56, stretch=False, anchor="center")
    tree.column("profile_dir", width=105, stretch=False, anchor="w")
    tree.column("profile_name", width=145, stretch=False, anchor="w")
    tree.column("account_role", width=135, stretch=False, anchor="w")
    tree.column("email", width=235, stretch=False, anchor="w")
    tree.column("ai_plan", width=220, stretch=True, anchor="w")
    tree.column("storage_plan", width=270, stretch=True, anchor="w")
    tree.column("status", width=165, stretch=False, anchor="w")

    tree.tag_configure("ai_paid", background=THEME["row_ai_bg"], foreground=THEME["row_ai_fg"])
    tree.tag_configure("storage_paid", background=THEME["row_storage_bg"], foreground=THEME["row_storage_fg"])
    tree.tag_configure("free", background=THEME["row_free_bg"], foreground=THEME["row_free_fg"])
    tree.tag_configure("logged_out", background=THEME["row_out_bg"], foreground=THEME["row_out_fg"])
    tree.tag_configure("error", background=THEME["row_err_bg"], foreground=THEME["row_err_fg"])
    tree.tag_configure("checking", background=THEME["row_check_bg"], foreground=THEME["row_check_fg"])
    tree.tag_configure("pending_main", background=THEME["row_free_bg"], foreground=THEME["text_primary"])
    tree.tag_configure("pending_sub", background=THEME["row_sub_bg"], foreground=THEME["row_sub_fg"])

    vsb = ttk.Scrollbar(table_card, orient="vertical", command=tree.yview)
    hsb = ttk.Scrollbar(table_card, orient="horizontal", command=tree.xview)
    tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)

    tree.grid(row=0, column=0, sticky="nsew")
    vsb.grid(row=0, column=1, sticky="ns")
    hsb.grid(row=1, column=0, sticky="ew")
    table_card.rowconfigure(0, weight=1)
    table_card.columnconfigure(0, weight=1)

    # ------------------------------------------------------------------
    # 5. THANH TRẠNG THÁI & TIẾN TRÌNH DƯỚI CÙNG
    # ------------------------------------------------------------------
    footer = tk.Frame(
        shell,
        bg=THEME["bg_surface"],
        highlightthickness=1,
        highlightbackground=THEME["border"],
        padx=14,
        pady=8,
    )
    footer.pack(fill="x")

    progress_bar = ttk.Progressbar(
        footer,
        orient="horizontal",
        length=240,
        mode="determinate",
        style="Modern.Horizontal.TProgressbar",
    )
    progress_bar.pack(side="right", padx=(12, 0))

    tk.Label(
        footer,
        textvariable=status_var,
        anchor="w",
        bg=THEME["bg_surface"],
        fg=THEME["text_secondary"],
        font=(font_family, 9),
    ).pack(side="left", fill="x", expand=True)

    # ------------------------------------------------------------------
    # QUẢN LÝ DÒNG PROFILE + MAIL CON & TƯƠNG TÁC BÀN PHÍM / CHUỘT
    # ------------------------------------------------------------------
    def rebuild_rows_from_profiles() -> None:
        table_rows.clear()
        row_by_id.clear()
        include_subs = bool(scan_sub_mails_var.get())

        for prof in all_profiles:
            accs = prof.known_accounts if include_subs else (prof.known_accounts[:1] if prof.known_accounts else [])
            if not accs:
                rid = prof.row_key_for_email("")
                r = TableAccountRow(
                    row_id=rid,
                    profile=prof,
                    email="",
                    role_label="Mail chính (u/0)",
                    is_primary_row=True,
                )
                table_rows.append(r)
                row_by_id[rid] = r
            else:
                for idx, acc in enumerate(accs):
                    rid = prof.row_key_for_email(acc.email)
                    role_disp = "Mail chính (u/0)" if idx == 0 else f"  └ {acc.role_label}"
                    r = TableAccountRow(
                        row_id=rid,
                        profile=prof,
                        email=acc.email,
                        role_label=role_disp,
                        is_primary_row=(idx == 0),
                    )
                    table_rows.append(r)
                    row_by_id[rid] = r

    def sync_discovered_accounts_into_profile(
        prof: ChromeProfileInfo,
        discovered: List[DiscoveredSessionAccount],
    ) -> None:
        new_entries: List[ProfileAccountEntry] = []
        for idx, d in enumerate(discovered):
            new_entries.append(
                ProfileAccountEntry(
                    email=d.email,
                    is_primary=(idx == 0),
                    index_hint=idx,
                )
            )
        if new_entries:
            prof.known_accounts = new_entries
            prof.email = new_entries[0].email
            placeholder_key = prof.row_key_for_email("")
            results_by_row_id.pop(placeholder_key, None)
            running_row_state.pop(placeholder_key, None)
            rebuild_rows_from_profiles()

    def _row_matches_filter(row: TableAccountRow) -> bool:
        q = search_query_var.get().strip().lower()
        if not q:
            return True
        res = results_by_row_id.get(row.row_id)
        email_val = (res.email if res else row.email) or ""
        haystack = (
            f"{row.profile.profile_dir} {row.profile.display_name} "
            f"{row.role_label} {email_val} "
            f"{(res.ai_plan if res else '')} {(res.storage_plan if res else '')}"
        ).lower()
        return q in haystack

    def _sync_select_buttons_visual() -> None:
        """Đồng bộ dấu tích xanh 'v' trên 2 nút Chọn tất cả / Bỏ chọn đúng theo trạng thái tick hiện tại."""
        visible_keys = {
            row_by_id[iid].profile.unique_key
            for iid in tree.get_children()
            if iid in row_by_id
        }
        if not visible_keys and not search_query_var.get().strip():
            visible_keys = {p.unique_key for p in all_profiles}

        all_checked = bool(visible_keys) and visible_keys.issubset(selected_profile_keys)
        none_checked = bool(visible_keys) and len(visible_keys & selected_profile_keys) == 0

        img_on = icons.get("chk_on")
        img_off = icons.get("chk_off")
        if img_on is not None and img_off is not None:
            sel_img = img_on if all_checked else img_off
            unsel_img = img_on if none_checked else img_off
            btn_select_all.configure(image=sel_img)
            btn_select_all.image = sel_img
            btn_unselect_all.configure(image=unsel_img)
            btn_unselect_all.image = unsel_img

    def update_summary_cards() -> None:
        stat_total_var.set(f"{len(all_profiles)} Profile ({len(selected_profile_keys)} chọn) • {len(table_rows)} Mail")
        active_row_ids = {r.row_id for r in table_rows}
        checked = [res for rid, res in results_by_row_id.items() if rid in active_row_ids]
        stat_checked_var.set(f"{len(checked)} / {len(table_rows)} Mail")
        _sync_select_buttons_visual()

    def refresh_table() -> None:
        existing_sel = tree.selection()
        for iid in tree.get_children():
            tree.delete(iid)

        for row in table_rows:
            if not _row_matches_filter(row):
                continue

            prof = row.profile
            is_sel = prof.unique_key in selected_profile_keys
            chk_icon = ("✔" if is_sel else "☐") if row.is_primary_row else ("✔" if is_sel else "—")

            res = results_by_row_id.get(row.row_id)
            run_msg = running_row_state.get(row.row_id)

            if run_msg:
                email_disp = (res.email if res else row.email) or "Đang dò mail..."
                ai_disp = "Đang kiểm tra ngầm..."
                st_disp = "Đang đọc dữ liệu..."
                status_disp = run_msg
                tag = "checking"
            elif res:
                email_disp = res.email or row.email or "—"
                ai_disp = res.ai_plan
                st_disp = res.storage_plan
                status_disp = res.status
                tag = (
                    res.plan_tier_code
                    if res.plan_tier_code in ("ai_paid", "storage_paid", "free", "logged_out", "error")
                    else "pending_main"
                )
            else:
                email_disp = row.email or "Chưa rõ (tự dò khi quét)"
                ai_disp = "—"
                st_disp = "—"
                status_disp = "Chờ kiểm tra"
                tag = "pending_main" if row.is_primary_row else "pending_sub"

            tree.insert(
                "",
                "end",
                iid=row.row_id,
                values=(
                    chk_icon,
                    prof.profile_dir if row.is_primary_row else f"  └ {prof.profile_dir}",
                    prof.display_name if row.is_primary_row else "",
                    row.role_label,
                    email_disp,
                    ai_disp,
                    st_disp,
                    status_disp,
                ),
                tags=(tag,),
            )

        if existing_sel and tree.exists(existing_sel[0]):
            tree.selection_set(existing_sel[0])
        update_summary_cards()

    def reload_profiles() -> None:
        nonlocal all_profiles
        root_path = Path(current_root_dir.get().strip())
        all_profiles = scan_chrome_profiles(root_path)

        selected_profile_keys.clear()
        for p in all_profiles:
            selected_profile_keys.add(p.unique_key)

        rebuild_rows_from_profiles()
        refresh_cdp_badge()
        refresh_table()

        if all_profiles:
            sub_cnt = sum(max(0, len(p.known_accounts) - 1) for p in all_profiles)
            status_var.set(
                f"Đã quét thấy {len(all_profiles)} Profile Chrome và {sub_cnt} mail con lưu sẵn (tổng {len(table_rows)} tài khoản)."
            )
        else:
            status_var.set(f"Không tìm thấy Profile Chrome nào tại '{root_path}'.")

    def select_all_visible(flag: bool) -> None:
        visible_ids = list(tree.get_children())
        if not visible_ids and not search_query_var.get().strip():
            # Nếu bảng chưa render hoặc trống bộ lọc, thao tác trực tiếp trên toàn bộ all_profiles
            if flag:
                for p in all_profiles:
                    selected_profile_keys.add(p.unique_key)
            else:
                selected_profile_keys.clear()
        else:
            for iid in visible_ids:
                row = row_by_id.get(iid)
                if not row:
                    continue
                if flag:
                    selected_profile_keys.add(row.profile.unique_key)
                else:
                    selected_profile_keys.discard(row.profile.unique_key)
        refresh_table()
        if flag:
            status_var.set(f"Đã chọn {len(selected_profile_keys)}/{len(all_profiles)} Profile để kiểm tra.")
        else:
            status_var.set(f"Đã bỏ chọn (còn {len(selected_profile_keys)}/{len(all_profiles)} Profile được chọn).")

    def _toggle_row_selection(iid: str) -> None:
        row = row_by_id.get(iid)
        if not row:
            return
        pk = row.profile.unique_key
        if pk in selected_profile_keys:
            selected_profile_keys.discard(pk)
        else:
            selected_profile_keys.add(pk)
        refresh_table()

    def on_tree_click(event: tk.Event) -> None:
        if tree.identify_region(event.x, event.y) != "cell":
            return
        col = tree.identify_column(event.x)
        iid = tree.identify_row(event.y)
        if iid and col == "#1":
            _toggle_row_selection(iid)

    def _open_row_in_chrome(row: TableAccountRow) -> None:
        res = results_by_row_id.get(row.row_id)
        target_em = (res.email if res else row.email) or ""
        try:
            open_profile_in_chrome(row.profile, GOOGLE_ONE_HOME_URL, email=target_em)
            status_var.set(f"Đã mở Google One cho '{target_em or row.profile.display_name}' trên {row.profile.profile_dir}.")
        except Exception as exc:
            messagebox.showerror("Lỗi mở Chrome", str(exc), parent=root)

    def on_tree_double_click(event: tk.Event) -> None:
        col = tree.identify_column(event.x)
        iid = tree.identify_row(event.y)
        if not iid or col == "#1":
            return
        row = row_by_id.get(iid)
        if row:
            _open_row_in_chrome(row)

    tree.bind("<Button-1>", on_tree_click)
    tree.bind("<Double-1>", on_tree_double_click)
    tree.bind("<space>", lambda _e: _toggle_row_selection(tree.selection()[0]) if tree.selection() else None)
    tree.bind("<Return>", lambda _e: _open_row_in_chrome(row_by_id[tree.selection()[0]]) if tree.selection() and tree.selection()[0] in row_by_id else None)
    search_query_var.trace_add("write", lambda *_: refresh_table())

    # Phím tắt hỗ trợ điều hướng bàn phím mượt mà
    root.bind("<Control-f>", lambda _e: (search_entry.focus_set(), search_entry.select_range(0, "end")))
    root.bind("<F5>", lambda _e: reload_profiles() if not is_checking else None)
    root.bind("<Escape>", lambda _e: search_query_var.set("") if search_query_var.get() else None)

    # Menu chuột phải trên từng dòng Mail / Profile
    ctx_menu = tk.Menu(root, tearoff=0, font=(font_family, 9), bg=THEME["bg_surface"], fg=THEME["text_primary"])

    def _get_selected_row() -> Optional[TableAccountRow]:
        sel = tree.selection()
        return row_by_id.get(sel[0]) if sel else None

    ctx_menu.add_command(
        label="Kiểm tra ngầm Profile chứa mail này",
        command=lambda: start_batch_check([_get_selected_row().profile]) if _get_selected_row() else None,
    )
    ctx_menu.add_command(
        label="Mở Google One đúng vào Mail này trên Chrome",
        command=lambda: _open_row_in_chrome(_get_selected_row()) if _get_selected_row() else None,
    )

    def on_right_click(event: tk.Event) -> None:
        iid = tree.identify_row(event.y)
        if iid:
            tree.selection_set(iid)
            ctx_menu.tk_popup(event.x_root, event.y_root)

    tree.bind("<Button-3>", on_right_click)

    # ------------------------------------------------------------------
    # LUỒNG CHẠY KIỂM TRA CHẠY ẨN & QUÉT MAIL CON
    # ------------------------------------------------------------------
    def start_batch_check(override_profiles: Optional[List[ChromeProfileInfo]] = None) -> None:
        nonlocal is_checking
        if is_checking:
            messagebox.showinfo("Đang chạy", "Chương trình đang thực hiện kiểm tra, vui lòng đợi hoặc nhấn Dừng.", parent=root)
            return

        targets = override_profiles if override_profiles is not None else [
            p for p in all_profiles if p.unique_key in selected_profile_keys
        ]
        if not targets:
            messagebox.showwarning("Chưa chọn Profile", "Vui lòng tích chọn ít nhất một Profile Chrome để kiểm tra.", parent=root)
            return

        if any(p.is_default_user_data for p in targets):
            def_ud = next(p.user_data_dir for p in targets if p.is_default_user_data)
            ready, _, _ = read_devtools_active_port(def_ud)
            if not ready:
                show_enable_cdp_dialog(auto_start_callback=lambda: start_batch_check(override_profiles))
                return

        is_checking = True
        stop_event.clear()
        start_btn.configure(state="disabled")
        stop_btn.configure(state="normal")

        total_profiles = len(targets)
        finished_profiles: set[str] = set()
        progress_bar.configure(maximum=max(1, len(table_rows)), value=0)

        conc = max(1, min(3, int(concurrency_var.get() or 1)))
        t_out = max(10.0, float(timeout_var.get() or 25.0))
        is_silent = bool(silent_mode_var.get())
        do_subs = bool(scan_sub_mails_var.get())
        close_tabs = bool(auto_close_var.get())
        checked_counter = 0

        def _on_status(msg: str) -> None:
            clean_msg = msg.lstrip("👻🔎📧⏳✅⚠️❌ ")
            root.after(0, lambda m=clean_msg: status_var.set(m))

        def _on_prof_start(prof: ChromeProfileInfo) -> None:
            def _ui() -> None:
                first_key = prof.row_key_for_email(prof.known_accounts[0].email if prof.known_accounts else "")
                running_row_state[first_key] = "Đang quét danh sách mail..."
                refresh_table()
            root.after(0, _ui)

        def _on_discovered(prof: ChromeProfileInfo, accounts: List[DiscoveredSessionAccount]) -> None:
            def _ui() -> None:
                sync_discovered_accounts_into_profile(prof, accounts)
                progress_bar.configure(maximum=max(1, len(table_rows)))
                refresh_table()
            root.after(0, _ui)

        def _on_acc_start(prof: ChromeProfileInfo, acc: DiscoveredSessionAccount) -> None:
            def _ui() -> None:
                rid = prof.row_key_for_email(acc.email)
                running_row_state[rid] = "Đang đọc Google One..."
                refresh_table()
            root.after(0, _ui)

        def _on_acc_done(prof: ChromeProfileInfo, res: GoogleOneCheckResult) -> None:
            nonlocal checked_counter
            def _ui() -> None:
                nonlocal checked_counter
                checked_counter += 1
                if res.email and "@" in res.email and not prof.known_accounts:
                    sync_discovered_accounts_into_profile(
                        prof,
                        [DiscoveredSessionAccount(email=res.email, role_label=res.account_role, authuser_idx=0)],
                    )

                rid = prof.row_key_for_email(res.email if "@" in (res.email or "") else "")
                if rid not in row_by_id and "@" in (res.email or ""):
                    prof.known_accounts.append(
                        ProfileAccountEntry(
                            email=res.email,
                            is_primary=False,
                            index_hint=len(prof.known_accounts),
                        )
                    )
                    rebuild_rows_from_profiles()

                running_row_state.pop(rid, None)
                running_row_state.pop(prof.row_key_for_email(""), None)
                results_by_row_id[rid] = res
                finished_profiles.add(prof.unique_key)
                progress_bar.configure(maximum=max(checked_counter, len(table_rows)), value=checked_counter)
                refresh_table()
            root.after(0, _ui)

        def _worker_thread() -> None:
            err_obj: Optional[Exception] = None
            try:
                asyncio.run(
                    run_batch_check_async(
                        profiles=targets,
                        concurrency=conc,
                        timeout_sec=t_out,
                        silent_mode=is_silent,
                        scan_sub_emails=do_subs,
                        auto_close_tab=close_tabs,
                        stop_event=stop_event,
                        on_status=_on_status,
                        on_profile_start=_on_prof_start,
                        on_accounts_discovered=_on_discovered,
                        on_account_start=_on_acc_start,
                        on_account_done=_on_acc_done,
                    )
                )
            except Exception as exc:
                err_obj = exc
            finally:
                root.after(0, lambda: _on_batch_finished(err_obj, len(finished_profiles), total_profiles, checked_counter))

        threading.Thread(target=_worker_thread, daemon=True).start()

    def _on_batch_finished(err: Optional[Exception], done_profs: int, total_profs: int, done_mails: int) -> None:
        nonlocal is_checking
        is_checking = False
        running_row_state.clear()
        start_btn.configure(state="normal")
        stop_btn.configure(state="disabled")
        refresh_cdp_badge()
        refresh_table()

        if isinstance(err, RemoteDebuggingNotEnabledError):
            status_var.set(f"Chưa bật kết nối Chrome: {err}")
            show_enable_cdp_dialog(None)
        elif err is not None:
            status_var.set(f"Lỗi: {err}")
            messagebox.showerror("Lỗi kết nối Chrome", str(err), parent=root)
        elif stop_event.is_set():
            status_var.set(f"Đã dừng kiểm tra ({done_profs}/{total_profs} Profile • {done_mails} Mail).")
        else:
            status_var.set(
                f"Hoàn tất kiểm tra ngầm {done_profs}/{total_profs} Profile (Tổng cộng {done_mails} tài khoản Mail)."
            )

    def stop_batch_check() -> None:
        if is_checking:
            stop_event.set()
            status_var.set("Đang dừng an toàn sau khi tài khoản hiện tại hoàn tất...")

    reload_profiles()

    if self_test:
        root.update()
        # Kiểm chứng trực tiếp nút Chọn tất cả / Bỏ chọn đồng bộ icon 'v' xanh và cấu trúc CSV
        btn_unselect_all.invoke()
        root.update()
        assert len(selected_profile_keys) == 0, "Bỏ chọn thất bại"
        if icons.get("chk_on") and icons.get("chk_off") and all_profiles:
            assert btn_select_all.image is icons["chk_off"], "Chọn tất cả vẫn hiện v khi đã bỏ chọn"
            assert btn_unselect_all.image is icons["chk_on"], "Bỏ chọn chưa hiện v xanh khi đang bỏ chọn"

        btn_select_all.invoke()
        root.update()
        assert len(selected_profile_keys) == len(all_profiles), "Chọn tất cả thất bại"
        if icons.get("chk_on") and icons.get("chk_off") and all_profiles:
            assert btn_select_all.image is icons["chk_on"], "Chọn tất cả chưa hiện v xanh"
            assert btn_unselect_all.image is icons["chk_off"], "Bỏ chọn vẫn hiện v khi đang chọn tất cả"

        if table_rows:
            results_by_row_id[table_rows[0].row_id] = GoogleOneCheckResult(
                profile_dir=table_rows[0].profile.profile_dir,
                profile_name=table_rows[0].profile.display_name,
                email=table_rows[0].email or "test@gmail.com",
                ai_plan="Không có (Miễn phí)",
                storage_plan="Miễn phí 15 GB",
                plan_tier_code="free",
            )
            csv_rows = build_csv_export_rows(table_rows, results_by_row_id)
            assert len(csv_rows) >= 1 and list(csv_rows[0].keys()) == [
                "Email",
                "Gói hiện tại",
                "Bộ nhớ (đã dùng/ tổng)",
                "Trạng thái",
            ], "Cấu trúc CSV không khớp"
        root.destroy()
        return

    def _periodic_badge_refresh() -> None:
        if not is_checking:
            refresh_cdp_badge()
        root.after(3000, _periodic_badge_refresh)

    root.after(3000, _periodic_badge_refresh)
    root.mainloop()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Moonikent - Check Google One Plan"
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--list-profiles",
        action="store_true",
        help="Liệt kê danh sách các Profile Chrome và các mail con tìm thấy trên máy rồi thoát.",
    )
    parser.add_argument(
        "--check-all",
        action="store_true",
        help="Chạy kiểm tra ngầm toàn bộ Profile & mail con trên CLI.",
    )
    parser.add_argument(
        "--profiles",
        help="Danh sách Profile hoặc Email cần kiểm tra trên CLI, phân tách bằng dấu phẩy.",
    )
    parser.add_argument(
        "--user-data-dir",
        help="Đường dẫn thư mục User Data tùy chỉnh.",
    )
    parser.add_argument(
        "--show-window",
        action="store_true",
        help="Hiển thị cửa sổ trình duyệt khi quét (mặc định là chạy ẩn hoàn toàn).",
    )
    parser.add_argument(
        "--primary-only",
        action="store_true",
        help="Chỉ kiểm tra mail chính (u/0), bỏ qua các mail con trong Profile.",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help="Số luồng Profile kiểm tra đồng thời (mặc định: 1).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=25.0,
        help="Thời gian chờ tải trang tối đa mỗi tài khoản (giây, mặc định: 25).",
    )
    parser.add_argument(
        "--keep-tabs",
        action="store_true",
        help="Giữ nguyên tab kiểm tra sau khi quét xong.",
    )
    parser.add_argument(
        "-o",
        "--output",
        help="Đường dẫn tệp JSON xuất kết quả khi chạy CLI.",
    )
    return parser


def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()
    if args.list_profiles or args.check_all or args.profiles:
        return run_cli(args)
    run_gui(self_test=bool(args.self_test))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
