"""Kiểm thử đơn vị cho bộ phân tích gói Google One, quét đa Profile và gộp mail con (multi-login)."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from chrome_profiles import (
    ProfileAccountEntry,
    canonicalize_google_email,
    is_same_google_email,
    scan_chrome_profiles,
)
from one_parser import (
    classify_google_one_snapshots,
    extract_storage_usage,
    merge_session_and_disk_accounts,
    should_verify_plans_page,
)


class TestGoogleOneParser(unittest.TestCase):
    def test_extract_storage_vietnamese_and_english(self) -> None:
        used, total = extract_storage_usage(["Đã dùng 14,25\u00a0GB trong tổng số 2\u00a0TB"])
        self.assertEqual(used, "14,25 GB")
        self.assertEqual(total, "2 TB")

        used_en, total_en = extract_storage_usage(["Using 3.8 GB of 15 GB"])
        self.assertEqual(used_en, "3.8 GB")
        self.assertEqual(total_en, "15 GB")

        used_pct, total_pct = extract_storage_usage(["Đã dùng 42% trong tổng số 100 GB"])
        self.assertEqual(used_pct, "42%")
        self.assertEqual(total_pct, "100 GB")

    def test_gmail_dot_and_googlemail_equivalence(self) -> None:
        self.assertTrue(is_same_google_email("a.minh.trinh@gmail.com", "aminhtrinh@googlemail.com"))
        self.assertEqual(canonicalize_google_email("User.Name+tag@Gmail.com"), "username@gmail.com")
        self.assertFalse(is_same_google_email("user.a@workspace.com", "usera@workspace.com"))

    def test_merge_session_and_disk_sub_emails(self) -> None:
        session_raw = [
            {"email": "main.acc@gmail.com", "isSignedOut": False, "authuser": 0},
            {"email": "sub1@gmail.com", "isSignedOut": False, "authuser": 1},
            {"email": "sub2_expired@gmail.com", "isSignedOut": True, "authuser": 2},
        ]
        disk_accs = [
            ProfileAccountEntry(email="mainacc@gmail.com", is_primary=True, index_hint=0),
            ProfileAccountEntry(email="sub3_disk_only@gmail.com", is_primary=False, index_hint=1),
        ]
        merged = merge_session_and_disk_accounts(session_raw, disk_accs, include_sub_emails=True)
        self.assertEqual(len(merged), 4)
        self.assertEqual(merged[0].email, "main.acc@gmail.com")
        self.assertEqual(merged[0].role_label, "Mail chính (u/0)")
        self.assertEqual(merged[1].email, "sub1@gmail.com")
        self.assertIn("Mail con #1", merged[1].role_label)
        self.assertTrue(merged[2].is_signed_out)
        self.assertEqual(merged[3].email, "sub3_disk_only@gmail.com")

        primary_only = merge_session_and_disk_accounts(session_raw, disk_accs, include_sub_emails=False)
        self.assertEqual(len(primary_only), 1)
        self.assertEqual(primary_only[0].email, "main.acc@gmail.com")

    def test_free_account_ignores_upsell_ads(self) -> None:
        home_snap = {
            "isSignedOut": False,
            "accountEmail": "freeuser@gmail.com",
            "isFreeHero": True,
            "headerBadges": ["Google One"],
            "storageCandidates": ["Đã dùng 4,1 GB trong tổng số 15 GB"],
            "currentPlanCards": [],
            "activePlanHints": [],
            "mainTextSnippet": (
                "Bộ nhớ lớn hơn và AI của Google trong một gói thuê bao. "
                "Google AI Pro 2 TB 489.000 ₫/tháng Đăng ký ngay."
            ),
        }
        self.assertFalse(should_verify_plans_page(home_snap))
        res = classify_google_one_snapshots("Default", "Cá nhân", "", home_snap)
        self.assertEqual(res.plan_tier_code, "free")
        self.assertEqual(res.ai_plan, "Không có (Miễn phí)")
        self.assertIn("Miễn phí 15 GB", res.storage_plan)

    def test_google_ai_pro_sub_email(self) -> None:
        home_snap = {
            "isSignedOut": False,
            "accountEmail": "sub_pro@gmail.com",
            "isFreeHero": False,
            "headerBadges": ["Google One AI Pro"],
            "storageCandidates": ["Đã dùng 128 GB trong tổng số 2 TB"],
            "currentPlanCards": [],
            "activePlanHints": ["Quyền lợi Google AI Pro đang hoạt động"],
            "mainTextSnippet": "Đã dùng 128 GB trong tổng số 2 TB",
        }
        plans_snap = {
            "currentPlanCards": ["Google AI Pro 2 TB Gemini Advanced Gói hiện tại"],
            "storageCandidates": [],
        }
        res = classify_google_one_snapshots(
            "Profile 1",
            "Work AI",
            "",
            home_snap,
            plans_snap=plans_snap,
            account_role="Mail con #1 (u/1)",
        )
        self.assertEqual(res.plan_tier_code, "ai_paid")
        self.assertEqual(res.account_role, "Mail con #1 (u/1)")
        self.assertEqual(res.ai_plan, "Google AI Pro")
        self.assertEqual(res.storage_plan, "Google AI Pro - 2 TB (Đã dùng 128 GB / 2 TB)")


class TestChromeProfileScannerWithSubEmails(unittest.TestCase):
    def test_scan_profiles_and_multiple_sub_accounts_in_preferences(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ud = Path(tmp)
            local_state = {
                "profile": {
                    "info_cache": {
                        "Profile 2": {"name": "Team MMO", "user_name": "primary@gmail.com"},
                        "Default": {"name": "Cá nhân", "user_name": "me@gmail.com"},
                    }
                }
            }
            (ud / "Local State").write_text(json.dumps(local_state), encoding="utf-8")
            (ud / "Default").mkdir()
            (ud / "Profile 2").mkdir()

            prefs_prof2 = {
                "profile": {"name": "Team MMO"},
                "account_info": [
                    {"email": "primary@gmail.com", "full_name": "Primary"},
                    {"email": "sub_mail_1@gmail.com", "full_name": "Sub One"},
                    {"email": "sub_mail_2@workspace.org", "full_name": "Sub Two"},
                ],
            }
            (ud / "Profile 2" / "Preferences").write_text(json.dumps(prefs_prof2), encoding="utf-8")

            profiles = scan_chrome_profiles(ud)
            self.assertEqual([p.profile_dir for p in profiles], ["Default", "Profile 2"])
            prof2 = profiles[1]
            self.assertEqual(len(prof2.known_accounts), 3)
            self.assertEqual(prof2.known_accounts[0].email, "primary@gmail.com")
            self.assertTrue(prof2.known_accounts[0].is_primary)
            self.assertEqual(prof2.known_accounts[1].email, "sub_mail_1@gmail.com")
            self.assertEqual(prof2.known_accounts[1].role_label, "Mail con #1 (u/1)")
            self.assertEqual(prof2.known_accounts[2].email, "sub_mail_2@workspace.org")
            self.assertEqual(prof2.known_accounts[2].role_label, "Mail con #2 (u/2)")


if __name__ == "__main__":
    unittest.main()
