"""Kiểm thử bảo mật (Cloudflare Security Audit) và định dạng xuất CSV 4 cột."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import TableAccountRow, build_csv_export_rows
from chrome_profiles import ChromeProfileInfo, read_devtools_active_port
from one_parser import GoogleOneCheckResult
from security_utils import (
    is_trusted_google_host,
    is_trusted_google_url,
    sanitize_csv_cell,
    validate_cdp_ws_url,
    validate_profile_dir_name,
)


class TestSecurityAuditControls(unittest.TestCase):
    def test_csv_formula_injection_neutralized(self) -> None:
        self.assertEqual(sanitize_csv_cell("=CMD('calc')"), "'=CMD('calc')")
        self.assertEqual(sanitize_csv_cell("  +1+1"), "'  +1+1")
        self.assertEqual(sanitize_csv_cell("-2+3"), "'-2+3")
        self.assertEqual(sanitize_csv_cell("@SUM(A1:A2)"), "'@SUM(A1:A2)")
        self.assertEqual(sanitize_csv_cell("user@gmail.com"), "user@gmail.com")
        self.assertEqual(sanitize_csv_cell("14,2 GB / 2 TB"), "14,2 GB / 2 TB")

    def test_strict_google_host_and_url_validation(self) -> None:
        self.assertTrue(is_trusted_google_url("https://one.google.com/home?g1_landing_page=1"))
        self.assertTrue(is_trusted_google_url("https://accounts.google.com/SignOutOptions"))
        self.assertFalse(is_trusted_google_url("http://one.google.com/home"))
        self.assertFalse(is_trusted_google_url("https://evil.com/?next=one.google.com"))
        self.assertFalse(is_trusted_google_url("https://one.google.com.evil.com/home"))
        self.assertFalse(is_trusted_google_host("fakeone.google.com", ("one.google.com",)))
        self.assertTrue(is_trusted_google_host("one.google.com", ("one.google.com",)))

    def test_cdp_ws_url_loopback_validation(self) -> None:
        ok_ws = validate_cdp_ws_url("ws://127.0.0.1:9222/devtools/browser/abc-123")
        self.assertEqual(ok_ws, "ws://127.0.0.1:9222/devtools/browser/abc-123")
        for bad in (
            "ws://192.168.1.50:9222/devtools/browser/abc",
            "ws://127.0.0.1:99999/devtools/browser/abc",
            "ws://127.0.0.1:9222/devtools/browser/abc?x=1",
            "http://127.0.0.1:9222/devtools/browser/abc",
            "ws://evil@127.0.0.1:9222/devtools/browser/abc",
        ):
            with self.assertRaises(ValueError):
                validate_cdp_ws_url(bad)

    def test_devtools_active_port_rejects_malformed_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ud = Path(tmp)
            (ud / "DevToolsActivePort").write_text("99999\n/../../evil\n", encoding="utf-8")
            ready, ws_url, _ = read_devtools_active_port(ud)
            self.assertFalse(ready)
            self.assertIsNone(ws_url)

    def test_profile_dir_cli_injection_blocked(self) -> None:
        self.assertEqual(validate_profile_dir_name("Profile 1"), "Profile 1")
        for bad in ("--gpu-launcher=calc.exe", "../Default", "a/b", ""):
            with self.assertRaises(ValueError):
                validate_profile_dir_name(bad)


class TestCsvExportSchema(unittest.TestCase):
    def test_csv_export_exact_four_columns_and_storage_ratio(self) -> None:
        prof = ChromeProfileInfo(
            user_data_dir="C:/Chrome/UserData",
            profile_dir="Default",
            display_name="Main",
            email="user@gmail.com",
            gaia_name="User",
            is_default_user_data=False,
        )
        row = TableAccountRow(
            row_id="r1",
            profile=prof,
            email="user@gmail.com",
            role_label="Mail chính (u/0)",
            is_primary_row=True,
        )
        res = GoogleOneCheckResult(
            profile_dir="Default",
            profile_name="Main",
            email="user@gmail.com",
            ai_plan="Google AI Pro",
            storage_plan="Google AI Pro - 2 TB (Đã dùng 14,2 GB / 2 TB)",
            used_storage="14,2 GB",
            total_storage="2 TB",
            plan_tier_code="ai_paid",
            status="Hoàn tất (Có gói AI)",
        )
        out = build_csv_export_rows([row], {"r1": res})
        self.assertEqual(len(out), 1)
        self.assertEqual(
            out[0],
            {
                "Email": "user@gmail.com",
                "Gói hiện tại": "Google AI Pro",
                "Bộ nhớ (đã dùng/ tổng)": "14,2 GB / 2 TB",
                "Trạng thái": "Hoàn tất (Có gói AI)",
            },
        )


if __name__ == "__main__":
    unittest.main()
