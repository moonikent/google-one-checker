"""
Lõi điều khiển Chrome qua CDP WebSocket:
  - Hỗ trợ chế độ Chạy ẩn (Ghost Window / Headless) không chiếm chuột, không hiện cửa sổ hay Taskbar.
  - Quét toàn bộ tài khoản Google (Mail chính + các Mail con multi-login) bên trong từng Profile.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
from pathlib import Path
import socket
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Set
import urllib.parse
import urllib.request
import uuid

import websockets

from chrome_profiles import (
    ChromeProfileInfo,
    GOOGLE_ONE_HOME_URL,
    GOOGLE_ONE_PLANS_URL,
    GOOGLE_ONE_SETTINGS_URL,
    GOOGLE_SIGNOUT_OPTIONS_URL,
    build_google_one_url_for_account,
    canonicalize_google_email,
    find_chrome_executable,
    is_same_google_email,
    read_devtools_active_port,
)
from one_parser import (
    DiscoveredSessionAccount,
    GoogleOneCheckResult,
    JS_EXTRACT_SESSION_ACCOUNTS,
    JS_INSPECT_GOOGLE_ONE,
    classify_google_one_snapshots,
    extract_storage_usage,
    merge_session_and_disk_accounts,
    should_verify_plans_page,
)
from security_utils import (
    is_trusted_google_host,
    is_trusted_google_url,
    validate_cdp_ws_url,
    validate_profile_dir_name,
    validate_user_data_path,
)
from win32_stealth import (
    build_stealth_startupinfo,
    catch_and_cloak_new_chrome_window,
    get_foreground_hwnd,
    get_visible_chrome_hwnds,
    lock_foreground_window,
)


class RemoteDebuggingNotEnabledError(Exception):
    """Ném ra khi thư mục User Data mặc định của Chrome chưa bật Remote Debugging."""


class ChromeConnectionError(Exception):
    """Lỗi chung khi kết nối hoặc điều khiển trình duyệt Chrome."""


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class CDPClient:
    """Trình khách JSON-RPC bất đồng bộ giao tiếp trực tiếp qua WebSocket CDP của Chrome."""

    def __init__(self, ws_url: str) -> None:
        self.ws_url = ws_url
        self._ws: Any = None
        self._next_id = 0
        self._pending: Dict[int, asyncio.Future] = {}
        self._reader_task: Optional[asyncio.Task] = None

    async def connect(self, open_timeout: float = 45.0) -> None:
        self._ws = await websockets.connect(
            self.ws_url,
            max_size=32 * 1024 * 1024,
            open_timeout=open_timeout,
            ping_interval=20,
            ping_timeout=20,
        )
        self._reader_task = asyncio.create_task(self._listen_loop())
        await self.send("Browser.getVersion", timeout=open_timeout)

    async def _listen_loop(self) -> None:
        try:
            async for raw_msg in self._ws:
                try:
                    data = json.loads(raw_msg)
                except Exception:
                    continue
                msg_id = data.get("id")
                if msg_id is not None and msg_id in self._pending:
                    fut = self._pending.pop(msg_id)
                    if not fut.done():
                        if "error" in data:
                            err = data["error"]
                            err_msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                            fut.set_exception(ChromeConnectionError(err_msg))
                        else:
                            fut.set_result(data.get("result", {}))
        except Exception as exc:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ChromeConnectionError(f"Mất kết nối WebSocket với Chrome: {exc}"))
            self._pending.clear()

    async def send(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        session_id: Optional[str] = None,
        timeout: float = 20.0,
    ) -> Dict[str, Any]:
        if not self._ws:
            raise ChromeConnectionError("Chưa khởi tạo kết nối WebSocket tới Chrome.")
        self._next_id += 1
        req_id = self._next_id
        payload: Dict[str, Any] = {"id": req_id, "method": method}
        if params:
            payload["params"] = params
        if session_id:
            payload["sessionId"] = session_id

        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[req_id] = fut

        await self._ws.send(json.dumps(payload))
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as exc:
            self._pending.pop(req_id, None)
            raise ChromeConnectionError(f"Quá thời gian chờ phản hồi từ Chrome ({method}).") from exc

    async def close(self) -> None:
        if self._reader_task:
            self._reader_task.cancel()
        if self._ws:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None


async def _resolve_ws_for_custom_user_data(
    chrome_exe: str,
    user_data_dir: str,
    silent_mode: bool,
    spawned_procs: List[subprocess.Popen],
) -> tuple[str, bool]:
    """
    Lấy `(ws_url, is_headless)` cho một thư mục User Data tùy chỉnh.
    Ở chế độ chạy ẩn (`silent_mode=True`), nếu Chrome chưa mở sẵn trên thư mục này thì chạy `--headless=new` 100% ngầm.
    """
    ready, ws_url, _ = read_devtools_active_port(user_data_dir)
    if ready and ws_url:
        return ws_url, False

    safe_ud = validate_user_data_path(user_data_dir)
    port = _find_free_port()
    cmd = [
        chrome_exe,
        f"--user-data-dir={safe_ud}",
        f"--remote-debugging-port={port}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if silent_mode:
        cmd.extend(["--headless=new", "--disable-gpu", "--window-size=1100,800"])
    cmd.append("about:blank")

    si = build_stealth_startupinfo(completely_hidden=silent_mode)
    proc = subprocess.Popen(
        cmd,
        startupinfo=si,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    spawned_procs.append(proc)

    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        ready, ws_url, _ = read_devtools_active_port(user_data_dir)
        if ready and ws_url:
            return ws_url, silent_mode

        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1.0) as resp:
                info = json.loads(resp.read(16384).decode("utf-8", errors="replace"))
                if info.get("webSocketDebuggerUrl"):
                    safe_ws = validate_cdp_ws_url(str(info["webSocketDebuggerUrl"]))
                    return safe_ws, silent_mode
        except Exception:
            pass
        await asyncio.sleep(0.3)

    raise ChromeConnectionError(f"Không thể khởi động cổng điều khiển cho thư mục: {user_data_dir}")


async def _evaluate_js_safely(
    cdp: CDPClient,
    session_id: str,
    expression: str,
    timeout: float = 10.0,
) -> Optional[Dict[str, Any]]:
    try:
        res = await cdp.send(
            "Runtime.evaluate",
            params={
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": True,
            },
            session_id=session_id,
            timeout=timeout,
        )
        val = res.get("result", {}).get("value")
        return val if isinstance(val, dict) else None
    except ChromeConnectionError as exc:
        msg = str(exc).lower()
        if "context" in msg or "navigat" in msg or "inspected target" in msg:
            return None
        raise


async def _reset_blank_before_navigate(cdp: CDPClient, session_id: str, url: str) -> None:
    """
    Làm sạch DOM về `about:blank` rất nhanh trước khi sang tài khoản kế tiếp,
    đảm bảo tuyệt đối không đọc nhầm DOM cũ của mail trước trong lúc mạng đang tải.
    """
    try:
        await cdp.send("Page.navigate", params={"url": "about:blank"}, session_id=session_id, timeout=5.0)
        await asyncio.sleep(0.08)
    except Exception:
        pass
    await cdp.send("Page.navigate", params={"url": url}, session_id=session_id, timeout=15.0)


async def _wait_for_session_accounts_snapshot(
    cdp: CDPClient,
    session_id: str,
    timeout_sec: float = 7.0,
) -> Dict[str, Any]:
    """Đợi trang `accounts.google.com/SignOutOptions` tải danh sách các mail trong Profile."""
    deadline = time.monotonic() + timeout_sec
    last_snap: Dict[str, Any] = {}

    while time.monotonic() < deadline:
        snap = await _evaluate_js_safely(cdp, session_id, JS_EXTRACT_SESSION_ACCOUNTS, timeout=6.0)
        if snap:
            last_snap = snap
            ready = snap.get("readyState") in ("interactive", "complete")
            if ready and (snap.get("accounts") or snap.get("isLoginRedirect")):
                await asyncio.sleep(0.25)
                final_snap = await _evaluate_js_safely(cdp, session_id, JS_EXTRACT_SESSION_ACCOUNTS, timeout=6.0)
                return final_snap or snap
        await asyncio.sleep(0.35)

    return last_snap


async def _wait_for_home_snapshot(
    cdp: CDPClient,
    session_id: str,
    timeout_sec: float,
) -> Dict[str, Any]:
    """Chờ trang Google One Home hoặc trang đăng nhập hiển thị ổn định rồi chụp dữ liệu DOM."""
    deadline = time.monotonic() + timeout_sec
    last_snap: Dict[str, Any] = {}
    signed_out_hits = 0

    while time.monotonic() < deadline:
        snap = await _evaluate_js_safely(cdp, session_id, JS_INSPECT_GOOGLE_ONE, timeout=8.0)
        if snap and snap.get("url") != "about:blank":
            last_snap = snap
            ready = snap.get("readyState") in ("interactive", "complete")
            if snap.get("isSignedOut") and ready:
                signed_out_hits += 1
                if signed_out_hits >= 2:
                    return snap
            else:
                signed_out_hits = 0

            if ready and is_trusted_google_host(str(snap.get("hostname") or ""), ("one.google.com",)):
                _, total = extract_storage_usage(
                    list(snap.get("storageCandidates") or []),
                    fallback_text=str(snap.get("mainTextSnippet") or ""),
                )
                if total or snap.get("currentPlanCards"):
                    await asyncio.sleep(0.55)
                    refreshed = await _evaluate_js_safely(cdp, session_id, JS_INSPECT_GOOGLE_ONE, timeout=8.0)
                    return refreshed or snap

        await asyncio.sleep(0.55)

    return last_snap


async def _navigate_and_capture_plans(
    cdp: CDPClient,
    session_id: str,
    url: str,
    wait_sec: float = 7.0,
) -> Optional[Dict[str, Any]]:
    """Điều hướng ngay trong tab ẩn hiện tại sang /plans hoặc /settings để lấy thẻ 'Gói hiện tại'."""
    try:
        await _reset_blank_before_navigate(cdp, session_id, url)
    except Exception:
        return None

    await asyncio.sleep(1.0)
    deadline = time.monotonic() + wait_sec
    last_snap: Optional[Dict[str, Any]] = None

    while time.monotonic() < deadline:
        snap = await _evaluate_js_safely(cdp, session_id, JS_INSPECT_GOOGLE_ONE, timeout=8.0)
        if snap and snap.get("url") != "about:blank":
            last_snap = snap
            if snap.get("readyState") == "complete":
                if snap.get("currentPlanCards") or snap.get("hasPlansListLoaded"):
                    await asyncio.sleep(0.45)
                    final_snap = await _evaluate_js_safely(cdp, session_id, JS_INSPECT_GOOGLE_ONE, timeout=8.0)
                    return final_snap or snap
        await asyncio.sleep(0.55)

    return last_snap


async def _find_opened_target_id(
    cdp: CDPClient,
    before_ids: Set[str],
    marker_token: str,
    wait_sec: float = 14.0,
) -> Optional[str]:
    deadline = time.monotonic() + wait_sec
    encoded_marker = urllib.parse.quote(marker_token, safe="")

    while time.monotonic() < deadline:
        res = await cdp.send("Target.getTargets", timeout=8.0)
        infos = res.get("targetInfos") or []

        for info in infos:
            if info.get("type") != "page":
                continue
            t_url = str(info.get("url") or "")
            if marker_token in t_url or encoded_marker in t_url:
                return str(info["targetId"])

        for info in infos:
            if info.get("type") != "page":
                continue
            tid = str(info.get("targetId") or "")
            t_url = str(info.get("url") or "")
            if tid and tid not in before_ids and is_trusted_google_url(t_url):
                return tid

        await asyncio.sleep(0.25)

    return None


async def _move_target_window_offscreen_cdp(cdp: CDPClient, target_id: str) -> None:
    """Đẩy cửa sổ chứa tab ra ngoài vùng hiển thị qua CDP như lớp bảo vệ thứ 2."""
    try:
        win_res = await cdp.send("Browser.getWindowForTarget", params={"targetId": target_id}, timeout=4.0)
        win_id = win_res.get("windowId")
        if win_id is not None:
            await cdp.send(
                "Browser.setWindowBounds",
                params={
                    "windowId": win_id,
                    "bounds": {
                        "left": -32000,
                        "top": -32000,
                        "width": 1100,
                        "height": 800,
                        "windowState": "normal",
                    },
                },
                timeout=4.0,
            )
    except Exception:
        pass


async def _inspect_single_account_in_session(
    cdp: CDPClient,
    session_id: str,
    profile: ChromeProfileInfo,
    target_email: str,
    role_label: str,
    authuser_idx: Optional[int],
    timeout_sec: float,
    already_loaded_home_snap: Optional[Dict[str, Any]] = None,
) -> GoogleOneCheckResult:
    """Kiểm tra gói AI & Bộ nhớ cho 1 tài khoản (Mail chính hoặc Mail con) trong phiên tab đã mở."""
    if already_loaded_home_snap is not None:
        home_snap = already_loaded_home_snap
    else:
        home_url = build_google_one_url_for_account(
            GOOGLE_ONE_HOME_URL,
            email=target_email,
            authuser_idx=authuser_idx,
        )
        await _reset_blank_before_navigate(cdp, session_id, home_url)
        home_snap = await _wait_for_home_snapshot(cdp, session_id, timeout_sec=timeout_sec)

    if not home_snap:
        return GoogleOneCheckResult(
            profile_dir=profile.profile_dir,
            profile_name=profile.display_name,
            email=target_email or profile.email or "—",
            account_role=role_label,
            ai_plan="Không phản hồi",
            storage_plan="Không phản hồi",
            plan_tier_code="error",
            status="Quá thời gian tải trang Google One",
            checked_at=datetime.now().strftime("%H:%M:%S %d/%m/%Y"),
        )

    # Xác thực email thực tế trên trang khớp với mail con đang yêu cầu kiểm tra
    actual_email = str(home_snap.get("accountEmail") or "").strip().lower()
    if target_email and "@" in target_email:
        if home_snap.get("isSignedOut") or (actual_email and not is_same_google_email(actual_email, target_email)):
            return GoogleOneCheckResult(
                profile_dir=profile.profile_dir,
                profile_name=profile.display_name,
                email=target_email,
                account_role=role_label,
                ai_plan="Chưa đăng nhập",
                storage_plan="Chưa đăng nhập",
                plan_tier_code="logged_out",
                status="Đã đăng xuất / Hết phiên",
                checked_at=datetime.now().strftime("%H:%M:%S %d/%m/%Y"),
            )

    plans_snap: Optional[Dict[str, Any]] = None
    settings_snap: Optional[Dict[str, Any]] = None

    if should_verify_plans_page(home_snap):
        plans_url = build_google_one_url_for_account(
            GOOGLE_ONE_PLANS_URL,
            email=target_email or actual_email,
            authuser_idx=authuser_idx,
        )
        plans_snap = await _navigate_and_capture_plans(
            cdp,
            session_id,
            plans_url,
            wait_sec=min(8.0, max(4.5, timeout_sec * 0.35)),
        )

        _, total_st = extract_storage_usage(list(home_snap.get("storageCandidates") or []))
        if total_st and "15 GB" not in total_st.upper() and not (plans_snap or {}).get("currentPlanCards"):
            settings_url = build_google_one_url_for_account(
                GOOGLE_ONE_SETTINGS_URL,
                email=target_email or actual_email,
                authuser_idx=authuser_idx,
            )
            settings_snap = await _navigate_and_capture_plans(
                cdp,
                session_id,
                settings_url,
                wait_sec=4.5,
            )

    return classify_google_one_snapshots(
        profile_dir=profile.profile_dir,
        profile_name=profile.display_name,
        fallback_email=target_email or actual_email or profile.email,
        home_snap=home_snap,
        plans_snap=plans_snap,
        settings_snap=settings_snap,
        account_role=role_label,
    )


async def check_profile_and_sub_emails_async(
    cdp: CDPClient,
    chrome_exe: str,
    profile: ChromeProfileInfo,
    is_headless_instance: bool = False,
    silent_mode: bool = True,
    scan_sub_emails: bool = True,
    timeout_sec: float = 25.0,
    auto_close_tab: bool = True,
    stop_event: Optional[Any] = None,
    target_open_lock: Optional[asyncio.Lock] = None,
    on_status: Optional[Callable[[str], None]] = None,
    on_accounts_discovered: Optional[Callable[[ChromeProfileInfo, List[DiscoveredSessionAccount]], None]] = None,
    on_account_start: Optional[Callable[[ChromeProfileInfo, DiscoveredSessionAccount], None]] = None,
    on_account_done: Optional[Callable[[ChromeProfileInfo, GoogleOneCheckResult], None]] = None,
) -> List[GoogleOneCheckResult]:
    """
    Mở phiên ngầm cho một Profile Chrome, tự động dò tìm toàn bộ Mail chính + các Mail con bên trong
    và kiểm tra gói AI + gói bộ nhớ của từng mail.
    """
    mode_label = "chế độ ẩn" if silent_mode else "trực tiếp"
    if on_status:
        on_status(f"👻 Đang khởi tạo phiên {mode_label} cho {profile.display_name} ({profile.profile_dir})...")

    marker = f"g1chk_{uuid.uuid4().hex[:10]}"
    initial_base = GOOGLE_SIGNOUT_OPTIONS_URL if scan_sub_emails else GOOGLE_ONE_HOME_URL
    sep = "&" if "?" in initial_base else "?"
    launch_url = f"{initial_base}{sep}utm_source={marker}"

    lock = target_open_lock or asyncio.Lock()
    async with lock:
        before_res = await cdp.send("Target.getTargets", timeout=10.0)
        before_ids = {
            str(t.get("targetId"))
            for t in (before_res.get("targetInfos") or [])
            if t.get("type") == "page" and t.get("targetId")
        }

        saved_fg = get_foreground_hwnd() if silent_mode else 0
        before_hwnds = get_visible_chrome_hwnds() if (silent_mode and not is_headless_instance) else set()

        safe_prof_dir = validate_profile_dir_name(profile.profile_dir)
        cmd = [chrome_exe]
        if not profile.is_default_user_data:
            safe_ud = validate_user_data_path(profile.user_data_dir)
            cmd.append(f"--user-data-dir={safe_ud}")
        cmd.append(f"--profile-directory={safe_prof_dir}")

        if is_headless_instance:
            cmd.extend(["--headless=new", "--disable-gpu"])
        elif silent_mode:
            # Mở cửa sổ phụ tách biệt nằm ngoài màn hình để không động chạm vào cửa sổ Chrome người dùng đang mở
            cmd.extend([
                "--new-window",
                "--window-position=-32000,-32000",
                "--window-size=1100,800",
            ])

        cmd.append(launch_url)
        si = build_stealth_startupinfo(completely_hidden=is_headless_instance)
        subprocess.Popen(
            cmd,
            startupinfo=si,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )

        cloak_task: Optional[asyncio.Task] = None
        if silent_mode and not is_headless_instance:
            cloak_task = asyncio.create_task(
                asyncio.to_thread(catch_and_cloak_new_chrome_window, before_hwnds, saved_fg, 2.2)
            )

        target_id = await _find_opened_target_id(cdp, before_ids, marker, wait_sec=min(15.0, timeout_sec))
        if cloak_task:
            try:
                await cloak_task
            except Exception:
                pass

    if not target_id:
        err_res = GoogleOneCheckResult(
            profile_dir=profile.profile_dir,
            profile_name=profile.display_name,
            email=profile.email or "—",
            account_role="Mail chính (u/0)",
            ai_plan="Lỗi mở phiên",
            storage_plan="Lỗi mở phiên",
            plan_tier_code="error",
            status="Không khởi tạo được tab kiểm tra",
            checked_at=datetime.now().strftime("%H:%M:%S %d/%m/%Y"),
        )
        if on_account_done:
            on_account_done(profile, err_res)
        return [err_res]

    if silent_mode and not is_headless_instance:
        await _move_target_window_offscreen_cdp(cdp, target_id)

    profile_results: List[GoogleOneCheckResult] = []
    try:
        attach_res = await cdp.send(
            "Target.attachToTarget",
            params={"targetId": target_id, "flatten": True},
            timeout=10.0,
        )
        session_id = str(attach_res.get("sessionId") or "")
        if not session_id:
            raise ChromeConnectionError("Không lấy được sessionId cho tab kiểm tra.")

        await cdp.send("Page.enable", session_id=session_id, timeout=8.0)
        await cdp.send("Runtime.enable", session_id=session_id, timeout=8.0)

        # Bước 1: Dò toàn bộ Mail chính + Mail con trong Profile
        session_accounts_raw: List[Dict[str, Any]] = []
        entire_profile_signed_out = False

        if scan_sub_emails:
            if on_status:
                on_status(f"🔎 Đang quét danh sách mail chính & mail con trong {profile.display_name}...")
            so_snap = await _wait_for_session_accounts_snapshot(cdp, session_id, timeout_sec=7.5)
            session_accounts_raw = list(so_snap.get("accounts") or [])
            entire_profile_signed_out = bool(so_snap.get("isLoginRedirect")) and not session_accounts_raw

        merged_accounts = merge_session_and_disk_accounts(
            session_accounts_raw=session_accounts_raw,
            disk_accounts=profile.known_accounts,
            include_sub_emails=scan_sub_emails,
        )

        # Trường hợp Profile chưa từng lưu mail nào trong Preferences và SignOutOptions cũng trống:
        # Kiểm tra trực tiếp trang chủ Google One (/u/0, /u/1...)
        if not merged_accounts:
            if scan_sub_emails:
                await _reset_blank_before_navigate(cdp, session_id, GOOGLE_ONE_HOME_URL)
            home_u0 = await _wait_for_home_snapshot(cdp, session_id, timeout_sec=timeout_sec)
            u0_email = str(home_u0.get("accountEmail") or "").strip().lower()

            if not u0_email or home_u0.get("isSignedOut"):
                out_res = classify_google_one_snapshots(
                    profile_dir=profile.profile_dir,
                    profile_name=profile.display_name,
                    fallback_email=profile.email or "Chưa đăng nhập",
                    home_snap={"isSignedOut": True},
                    account_role="Mail chính (u/0)",
                )
                profile_results.append(out_res)
                if on_account_done:
                    on_account_done(profile, out_res)
                return profile_results

            # Kiểm tra u/0 vừa phát hiện
            u0_acc = DiscoveredSessionAccount(email=u0_email, role_label="Mail chính (u/0)", authuser_idx=0)
            if on_accounts_discovered:
                on_accounts_discovered(profile, [u0_acc])
            if on_account_start:
                on_account_start(profile, u0_acc)

            res0 = await _inspect_single_account_in_session(
                cdp=cdp,
                session_id=session_id,
                profile=profile,
                target_email=u0_email,
                role_label=u0_acc.role_label,
                authuser_idx=0,
                timeout_sec=timeout_sec,
                already_loaded_home_snap=home_u0,
            )
            profile_results.append(res0)
            if on_account_done:
                on_account_done(profile, res0)

            # Dò tiếp /u/1, /u/2... phòng trường hợp SignOutOptions bị ẩn
            if scan_sub_emails:
                seen_canons = {canonicalize_google_email(u0_email)}
                for idx in range(1, 9):
                    if stop_event and stop_event.is_set():
                        break
                    probe_url = f"https://one.google.com/u/{idx}/home?g1_landing_page=1"
                    await _reset_blank_before_navigate(cdp, session_id, probe_url)
                    snap_n = await _wait_for_home_snapshot(cdp, session_id, timeout_sec=min(14.0, timeout_sec))
                    em_n = str(snap_n.get("accountEmail") or "").strip().lower()
                    if not em_n or snap_n.get("isSignedOut") or canonicalize_google_email(em_n) in seen_canons:
                        break
                    seen_canons.add(canonicalize_google_email(em_n))
                    sub_acc = DiscoveredSessionAccount(
                        email=em_n,
                        role_label=f"Mail con #{len(seen_canons) - 1} (u/{idx})",
                        authuser_idx=idx,
                    )
                    if on_account_start:
                        on_account_start(profile, sub_acc)
                    res_n = await _inspect_single_account_in_session(
                        cdp=cdp,
                        session_id=session_id,
                        profile=profile,
                        target_email=em_n,
                        role_label=sub_acc.role_label,
                        authuser_idx=idx,
                        timeout_sec=timeout_sec,
                        already_loaded_home_snap=snap_n,
                    )
                    profile_results.append(res_n)
                    if on_account_done:
                        on_account_done(profile, res_n)

            return profile_results

        # Trường hợp đã có danh sách Mail chính + các Mail con rõ ràng
        if on_accounts_discovered:
            on_accounts_discovered(profile, merged_accounts)

        for idx, acc in enumerate(merged_accounts):
            if stop_event and stop_event.is_set():
                break
            if on_account_start:
                on_account_start(profile, acc)

            if entire_profile_signed_out or acc.is_signed_out:
                out_res = GoogleOneCheckResult(
                    profile_dir=profile.profile_dir,
                    profile_name=profile.display_name,
                    email=acc.email,
                    account_role=acc.role_label,
                    ai_plan="Chưa đăng nhập",
                    storage_plan="Chưa đăng nhập",
                    plan_tier_code="logged_out",
                    status="Đã đăng xuất / Hết phiên",
                    checked_at=datetime.now().strftime("%H:%M:%S %d/%m/%Y"),
                )
                profile_results.append(out_res)
                if on_account_done:
                    on_account_done(profile, out_res)
                continue

            if on_status:
                on_status(
                    f"📧 [{profile.display_name}] Đang kiểm tra {acc.role_label}: {acc.email} ({idx + 1}/{len(merged_accounts)})..."
                )

            # Nếu scan_sub_emails=False thì tab mở ra ban đầu đã ở sẵn GOOGLE_ONE_HOME_URL của tài khoản chính
            preloaded = None
            if not scan_sub_emails and idx == 0:
                preloaded = await _wait_for_home_snapshot(cdp, session_id, timeout_sec=timeout_sec)

            res = await _inspect_single_account_in_session(
                cdp=cdp,
                session_id=session_id,
                profile=profile,
                target_email=acc.email,
                role_label=acc.role_label,
                authuser_idx=acc.authuser_idx,
                timeout_sec=timeout_sec,
                already_loaded_home_snap=preloaded,
            )
            profile_results.append(res)
            if on_account_done:
                on_account_done(profile, res)

        return profile_results

    except Exception as exc:
        err_res = GoogleOneCheckResult(
            profile_dir=profile.profile_dir,
            profile_name=profile.display_name,
            email=profile.email or "—",
            account_role="Mail chính (u/0)",
            ai_plan="Lỗi kiểm tra",
            storage_plan="Lỗi kiểm tra",
            plan_tier_code="error",
            status=f"Lỗi: {exc}",
            checked_at=datetime.now().strftime("%H:%M:%S %d/%m/%Y"),
        )
        if on_account_done:
            on_account_done(profile, err_res)
        return [err_res]
    finally:
        if auto_close_tab and target_id:
            try:
                await cdp.send("Target.closeTarget", params={"targetId": target_id}, timeout=5.0)
            except Exception:
                pass


async def run_batch_check_async(
    profiles: List[ChromeProfileInfo],
    concurrency: int = 1,
    timeout_sec: float = 25.0,
    silent_mode: bool = True,
    scan_sub_emails: bool = True,
    auto_close_tab: bool = True,
    stop_event: Optional[Any] = None,
    on_status: Optional[Callable[[str], None]] = None,
    on_profile_start: Optional[Callable[[ChromeProfileInfo], None]] = None,
    on_accounts_discovered: Optional[Callable[[ChromeProfileInfo, List[DiscoveredSessionAccount]], None]] = None,
    on_account_start: Optional[Callable[[ChromeProfileInfo, DiscoveredSessionAccount], None]] = None,
    on_account_done: Optional[Callable[[ChromeProfileInfo, GoogleOneCheckResult], None]] = None,
) -> List[GoogleOneCheckResult]:
    """Chạy kiểm tra hàng loạt nhiều Profile Chrome cùng toàn bộ mail con bên trong."""
    chrome_exe = find_chrome_executable()
    if not chrome_exe:
        raise ChromeConnectionError("Không tìm thấy trình duyệt Google Chrome (chrome.exe) trên máy tính.")

    for prof in profiles:
        if prof.is_default_user_data:
            ready, _, reason = read_devtools_active_port(prof.user_data_dir)
            if not ready:
                raise RemoteDebuggingNotEnabledError(reason)
            break

    cdp_pool: Dict[str, CDPClient] = {}
    headless_flags: Dict[str, bool] = {}
    open_locks: Dict[str, asyncio.Lock] = {}
    spawned_procs: List[subprocess.Popen] = []
    all_results: List[GoogleOneCheckResult] = []
    sem = asyncio.Semaphore(max(1, min(concurrency, 4)))

    if silent_mode:
        lock_foreground_window(True)

    try:
        unique_ud_dirs: Dict[str, bool] = {}
        for p in profiles:
            key = str(Path(p.user_data_dir).resolve())
            unique_ud_dirs[key] = p.is_default_user_data

        for ud_dir, is_default in unique_ud_dirs.items():
            if stop_event and stop_event.is_set():
                break
            if is_default:
                ready, ws_url, reason = read_devtools_active_port(ud_dir)
                if not ready or not ws_url:
                    raise RemoteDebuggingNotEnabledError(reason)
                is_hl = False
                if on_status:
                    on_status(
                        "⏳ Đang kết nối ngầm tới Chrome... (Nếu lần đầu Chrome hỏi 'Allow remote debugging?', hãy nhấn Allow)."
                    )
            else:
                if on_status:
                    on_status(f"👻 Đang khởi tạo phiên Chrome ngầm cho thư mục: {Path(ud_dir).name}...")
                ws_url, is_hl = await _resolve_ws_for_custom_user_data(
                    chrome_exe, ud_dir, silent_mode=silent_mode, spawned_procs=spawned_procs
                )

            client = CDPClient(ws_url)
            await client.connect(open_timeout=45.0)
            cdp_pool[ud_dir] = client
            headless_flags[ud_dir] = is_hl
            open_locks[ud_dir] = asyncio.Lock()

        async def _worker(prof: ChromeProfileInfo) -> List[GoogleOneCheckResult]:
            if stop_event and stop_event.is_set():
                return []
            async with sem:
                if stop_event and stop_event.is_set():
                    return []
                if on_profile_start:
                    on_profile_start(prof)

                ud_key = str(Path(prof.user_data_dir).resolve())
                cdp = cdp_pool[ud_key]
                lock = open_locks[ud_key]
                is_hl = headless_flags[ud_key]

                return await check_profile_and_sub_emails_async(
                    cdp=cdp,
                    chrome_exe=chrome_exe,
                    profile=prof,
                    is_headless_instance=is_hl,
                    silent_mode=silent_mode,
                    scan_sub_emails=scan_sub_emails,
                    timeout_sec=timeout_sec,
                    auto_close_tab=auto_close_tab,
                    stop_event=stop_event,
                    target_open_lock=lock,
                    on_status=on_status,
                    on_accounts_discovered=on_accounts_discovered,
                    on_account_start=on_account_start,
                    on_account_done=on_account_done,
                )

        tasks = [asyncio.create_task(_worker(p)) for p in profiles]
        nested = await asyncio.gather(*tasks)
        for group in nested:
            all_results.extend(group)
        return all_results

    finally:
        if silent_mode:
            lock_foreground_window(False)
        for client in cdp_pool.values():
            await client.close()
        for proc in spawned_procs:
            try:
                proc.terminate()
            except Exception:
                pass
