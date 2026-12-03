"""Bộ trích xuất danh sách mail con (multi-login), phân tích DOM và phân loại gói Google One."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import re
from typing import Any, Dict, List, Optional, Tuple

from chrome_profiles import (
    ProfileAccountEntry,
    canonicalize_google_email,
)


# Đoạn mã JS trích xuất TOÀN BỘ tài khoản Google (Mail chính + các Mail con đang đăng nhập hoặc hết phiên)
# từ trang nhẹ https://accounts.google.com/SignOutOptions
JS_EXTRACT_SESSION_ACCOUNTS = r"""
(() => {
  const clean = (s) => (s || '').replace(/[\u00a0\u202f]/g, ' ').replace(/\s+/g, ' ').trim();
  const href = window.location.href || '';
  const hostname = window.location.hostname || '';
  const pathname = window.location.pathname || '';
  const readyState = document.readyState || '';

  const isLoginRedirect = pathname.includes('/ServiceLogin') || pathname.includes('/v3/signin') || pathname.includes('/AccountChooser');
  const emailGlobalRx = /[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}/g;
  const signedOutRx = /(đã đăng xuất|phiên đã hết hạn|đăng nhập lại|không hoạt động|signed out|session expired|sign in again|inactive)/i;

  const found = [];
  const seen = new Set();

  // Quét từng khối phần tử nhỏ chứa địa chỉ email để biết rõ mail nào còn sống, mail nào đã đăng xuất
  const candidates = document.querySelectorAll('li, a, button, [role="listitem"], [data-email], div');
  for (const el of candidates) {
    const rawTxt = clean((el.getAttribute && el.getAttribute('data-email') ? el.getAttribute('data-email') + ' ' : '') + (el.innerText || ''));
    if (!rawTxt || rawTxt.length > 260) continue;

    const emails = rawTxt.match(emailGlobalRx);
    if (!emails || emails.length !== 1) continue;

    const email = emails[0].toLowerCase();
    if (seen.has(email)) continue;

    // Trích ngữ cảnh thẻ bao quanh gần nhất chứa đúng 1 email này
    let containerTxt = rawTxt;
    let authuser = null;
    let cur = el;
    for (let d = 0; d < 4 && cur; d++) {
      const t = clean(cur.innerText || '');
      const mList = t.match(emailGlobalRx) || [];
      const uniq = new Set(mList.map((x) => x.toLowerCase()));
      if (uniq.size === 1 && t.length <= 300) {
        containerTxt = t;
        const link = cur.tagName === 'A' ? cur : cur.querySelector?.('a[href]');
        if (link && link.href) {
          const au = link.href.match(/(?:authuser=|\/u\/)(\d+)/i);
          if (au) authuser = parseInt(au[1], 10);
        }
      }
      cur = cur.parentElement;
    }

    seen.add(email);
    found.push({
      email,
      isSignedOut: signedOutRx.test(containerTxt),
      authuser,
      contextSnippet: containerTxt.slice(0, 160)
    });
  }

  return {
    url: href,
    hostname,
    pathname,
    readyState,
    isLoginRedirect: isLoginRedirect && found.length === 0,
    accounts: found
  };
})();
"""


# Đoạn mã JS thực thi trực tiếp trên one.google.com để thu thập dữ liệu gói AI & Bộ nhớ
JS_INSPECT_GOOGLE_ONE = r"""
(() => {
  const clean = (s) => (s || '').replace(/[\u00a0\u202f]/g, ' ').replace(/\s+/g, ' ').trim();
  const isVisible = (el) => {
    if (!el || !el.getBoundingClientRect) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };

  const href = window.location.href || '';
  const hostname = window.location.hostname || '';
  const pathname = window.location.pathname || '';
  const readyState = document.readyState || '';
  const title = clean(document.title);

  // 1. Tìm email đang mở thực tế trên thanh Google Bar góc phải
  let accountEmail = '';
  let accountName = '';
  const emailRegex = /([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})/;

  const accountSelectors = [
    'a[aria-label*="@"]',
    'button[aria-label*="@"]',
    'div[aria-label*="@"]',
    '[data-email*="@"]',
    'a[href*="SignOutOptions"]'
  ];
  for (const sel of accountSelectors) {
    const nodes = document.querySelectorAll(sel);
    for (const node of nodes) {
      const candidate = clean(node.getAttribute('data-email') || node.getAttribute('aria-label') || node.textContent);
      const m = candidate.match(emailRegex);
      if (m) {
        accountEmail = m[1].toLowerCase();
        const nameMatch = candidate.match(/:\s*([^()]+?)\s*\(/);
        if (nameMatch) accountName = clean(nameMatch[1]);
        break;
      }
    }
    if (accountEmail) break;
  }

  // 2. Nhận diện trạng thái chưa đăng nhập / hết phiên (kiểm tra chính xác tên miền)
  const signInLinks = Array.from(document.querySelectorAll('a[href*="accounts.google.com/ServiceLogin"], a[href*="accounts.google.com/v3/signin"]'))
    .filter(isVisible);
  const hostLower = hostname.toLowerCase();
  const isLoginHost = hostLower === 'accounts.google.com';
  const isMarketingAbout = pathname.includes('/about') && !accountEmail;
  const isSignedOut = isLoginHost || isMarketingAbout || (!accountEmail && signInLinks.length > 0 && !pathname.includes('/home'));

  // 3. Quét thanh tiêu đề / huy hiệu thương hiệu ở đầu trang
  const headerBadges = [];
  const headerRoots = document.querySelectorAll('header, [role="banner"], nav');
  for (const root of headerRoots) {
    if (!isVisible(root)) continue;
    const txt = clean(root.innerText);
    if (txt && txt.length <= 300) {
      headerBadges.push(txt);
    }
  }

  // 4. Thu thập văn bản dung lượng bộ nhớ thực tế
  const storageCandidates = [];
  const storageRegexes = [
    /(?:Đã dùng|Đang dùng|Đã sử dụng)\s*[\d.,]+\s*(?:B|KB|MB|GB|TB)\s*(?:trong tổng số|trên tổng số|trong số|trên|trong|\/)\s*[\d.,]+\s*(?:GB|TB)/i,
    /[\d.,]+\s*(?:B|KB|MB|GB|TB)\s*(?:trong tổng số|trên tổng số|\/)\s*[\d.,]+\s*(?:GB|TB)\s*(?:đã dùng|đã được sử dụng)/i,
    /(?:Đã dùng|Đã sử dụng)\s*\d+\s*%\s*(?:trong tổng số|trên tổng số|của|trên)\s*[\d.,]+\s*(?:GB|TB)/i,
    /[\d.,]+\s*(?:B|KB|MB|GB|TB)\s*(?:of|out of|\/)\s*[\d.,]+\s*(?:GB|TB)\s*used/i,
    /Using\s*[\d.,]+\s*(?:B|KB|MB|GB|TB)\s*(?:of|out of)\s*[\d.,]+\s*(?:GB|TB)/i,
    /\d+\s*%\s*of\s*[\d.,]+\s*(?:GB|TB)\s*used/i
  ];

  const storageLinks = document.querySelectorAll('a[href*="/storage"], [role="progressbar"]');
  for (const el of storageLinks) {
    let cur = el;
    for (let depth = 0; depth < 4 && cur; depth++) {
      const t = clean(cur.getAttribute?.('aria-label') || cur.innerText || '');
      if (t && t.length <= 320 && /\b(GB|TB)\b/i.test(t)) {
        storageCandidates.push(t);
      }
      cur = cur.parentElement;
    }
  }

  const allElements = document.querySelectorAll('div, span, p, h1, h2, h3, a, section');
  for (const el of allElements) {
    if (el.children.length > 6) continue;
    const t = clean(el.innerText || el.getAttribute('aria-label') || '');
    if (!t || t.length > 220) continue;
    for (const rx of storageRegexes) {
      if (rx.test(t)) {
        storageCandidates.push(t);
        break;
      }
    }
  }

  // 5. Tìm thẻ đánh dấu "Gói hiện tại" / "Current plan"
  const currentPlanMarkers = /^(gói hiện tại|gói của bạn|gói đang dùng|đang sử dụng|current plan|your plan|your current plan|active plan)$/i;
  const currentPlanCards = [];
  for (const el of allElements) {
    if (el.children.length > 2) continue;
    const txt = clean(el.innerText || '');
    if (!txt || txt.length > 45) continue;
    if (currentPlanMarkers.test(txt) && isVisible(el)) {
      let card = el.parentElement;
      let bestText = '';
      for (let depth = 0; depth < 7 && card; depth++) {
        const cardTxt = clean(card.innerText || '');
        const currentCount = (cardTxt.match(/gói hiện tại|current plan/gi) || []).length;
        const buyButtonsCount = (cardTxt.match(/\b(nâng cấp|chọn gói|đăng ký ngay|upgrade|downgrade|hạ cấp|get started|mua)\b/gi) || []).length;
        if (cardTxt.length >= 15 && cardTxt.length <= 650 && currentCount <= 2 && buyButtonsCount === 0) {
          bestText = cardTxt;
        }
        card = card.parentElement;
      }
      if (bestText) {
        currentPlanCards.push(bestText);
      }
    }
  }

  // 6. Phát hiện biểu ngữ tài khoản Miễn phí chưa nâng cấp trên /home
  const mainEl = document.querySelector('main') || document.body;
  const mainText = clean(mainEl ? mainEl.innerText : '').slice(0, 6000);
  const freeHeroPatterns = [
    /bộ nhớ lớn hơn và ai của google trong một gói/i,
    /more storage and google ai in one plan/i,
    /nâng cấp lên google one/i,
    /get more storage with google one/i
  ];
  const isFreeHero = freeHeroPatterns.some((rx) => rx.test(mainText));

  // 7. Tìm các khối quyền lợi đang kích hoạt (loại trừ khối quảng cáo bán hàng có nút Mua/Giá tiền)
  const upsellRegex = /(đăng ký ngay|xem các gói|nhận ưu đãi|bắt đầu dùng thử|nâng cấp|mua thêm|subscribe|view plans|get offer|start trial|upgrade now|\/tháng|\/month|\/năm|\/year|₫\/tháng|\$\d)/i;
  const activePlanHints = [];
  const hintKeywords = /(google ai ultra|google ai pro|google ai plus|ai premium|gemini advanced|chia sẻ với gia đình|nhóm gia đình|người quản lý gia đình|shared with you|family group|family manager|gói thành viên|hủy gói thành viên|cancel membership)/i;

  const containers = document.querySelectorAll('section, article, [role="region"], [role="listitem"], c-wiz > div');
  for (const box of containers) {
    if (!isVisible(box)) continue;
    const t = clean(box.innerText || '');
    if (t.length < 10 || t.length > 550) continue;
    if (hintKeywords.test(t) && !upsellRegex.test(t)) {
      activePlanHints.push(t);
    }
  }

  const hasPlansListLoaded = /\b(100\s*GB|200\s*GB|2\s*TB|Google AI)\b/i.test(mainText);

  return {
    url: href,
    hostname,
    pathname,
    readyState,
    title,
    accountEmail,
    accountName,
    isSignedOut,
    isFreeHero,
    hasPlansListLoaded,
    headerBadges: Array.from(new Set(headerBadges)).slice(0, 8),
    storageCandidates: Array.from(new Set(storageCandidates)).slice(0, 12),
    currentPlanCards: Array.from(new Set(currentPlanCards)).slice(0, 6),
    activePlanHints: Array.from(new Set(activePlanHints)).slice(0, 12),
    mainTextSnippet: mainText.slice(0, 2500)
  };
})();
"""


@dataclass
class DiscoveredSessionAccount:
    """Thông tin một tài khoản phát hiện được sau khi gộp giữa phiên trình duyệt và Preferences."""

    email: str
    role_label: str              # "Mail chính (u/0)" | "Mail con #1 (u/1)" ...
    is_signed_out: bool = False
    authuser_idx: Optional[int] = None


@dataclass
class GoogleOneCheckResult:
    """Kết quả kiểm tra gói Google One cho một tài khoản (Mail chính hoặc Mail con) trong Profile."""

    profile_dir: str
    profile_name: str
    email: str
    account_role: str = "Mail chính (u/0)"
    ai_plan: str = ""             # Kết quả chính 1: Gói AI hiện tại
    storage_plan: str = ""        # Kết quả chính 2: Gói bộ nhớ
    used_storage: str = ""
    total_storage: str = ""
    plan_tier_code: str = "unknown"  # "ai_paid" | "storage_paid" | "free" | "logged_out" | "error"
    is_family_shared: bool = False
    status: str = "Hoàn tất"
    checked_at: str = ""
    raw_notes: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def merge_session_and_disk_accounts(
    session_accounts_raw: List[Dict[str, Any]],
    disk_accounts: List[ProfileAccountEntry],
    include_sub_emails: bool = True,
) -> List[DiscoveredSessionAccount]:
    """
    Hợp nhất danh sách tài khoản trực tiếp từ phiên `SignOutOptions` trên trình duyệt
    với danh sách tài khoản lưu trong `Preferences` của Profile Chrome.
    """
    merged: List[DiscoveredSessionAccount] = []
    seen_canon: Dict[str, int] = {}

    # 1. Ưu tiên danh sách thực tế từ phiên trình duyệt (đúng thứ tự u/0, u/1, u/2...)
    for idx, item in enumerate(session_accounts_raw):
        em = str(item.get("email") or "").strip().lower()
        if not em or "@" not in em:
            continue
        canon = canonicalize_google_email(em)
        if canon in seen_canon:
            continue
        pos = len(merged)
        seen_canon[canon] = pos
        au_raw = item.get("authuser")
        au_idx = int(au_raw) if isinstance(au_raw, int) else pos
        role = "Mail chính (u/0)" if pos == 0 else f"Mail con #{pos} (u/{au_idx})"
        merged.append(
            DiscoveredSessionAccount(
                email=em,
                role_label=role,
                is_signed_out=bool(item.get("isSignedOut")),
                authuser_idx=au_idx,
            )
        )

    # 2. Bổ sung thêm các mail từng lưu trong Preferences trên đĩa mà chưa xuất hiện ở trên
    for disk_acc in disk_accounts:
        em = disk_acc.email.strip().lower()
        if not em or "@" not in em:
            continue
        canon = canonicalize_google_email(em)
        if canon in seen_canon:
            continue
        pos = len(merged)
        seen_canon[canon] = pos
        role = "Mail chính (u/0)" if pos == 0 else f"Mail con #{pos}"
        merged.append(
            DiscoveredSessionAccount(
                email=em,
                role_label=role,
                is_signed_out=False,
                authuser_idx=None,
            )
        )

    if not include_sub_emails and merged:
        return [merged[0]]
    return merged


def _normalize_size_unit(raw_size: str) -> str:
    """Chuẩn hóa chuỗi dung lượng (ví dụ '2TB' -> '2 TB', '15  gb' -> '15 GB', '42 %' -> '42%')."""
    cleaned = re.sub(r"[\u00a0\u202f\s]+", " ", raw_size.strip())
    m = re.match(r"^([\d.,]+)\s*(B|KB|MB|GB|TB|%)$", cleaned, flags=re.IGNORECASE)
    if m:
        num, unit = m.group(1), m.group(2).upper()
        return f"{num}%" if unit == "%" else f"{num} {unit}"
    return cleaned


def extract_storage_usage(candidates: List[str], fallback_text: str = "") -> Tuple[str, str]:
    """Tách `(used_storage, total_storage)` từ các câu thông báo bộ nhớ trên Google One."""
    pool = list(candidates)
    if fallback_text:
        pool.append(fallback_text)

    patterns_used_total = [
        re.compile(
            r"(?:Đã dùng|Đang dùng|Đã sử dụng)\s*([\d.,]+\s*(?:B|KB|MB|GB|TB))\s*"
            r"(?:trong tổng số|trên tổng số|trong số|trên|trong|/)\s*([\d.,]+\s*(?:GB|TB))",
            re.IGNORECASE,
        ),
        re.compile(
            r"([\d.,]+\s*(?:B|KB|MB|GB|TB))\s*(?:trong tổng số|trên tổng số|/)\s*"
            r"([\d.,]+\s*(?:GB|TB))\s*(?:đã dùng|đã được sử dụng)",
            re.IGNORECASE,
        ),
        re.compile(
            r"(?:Using\s*)?([\d.,]+\s*(?:B|KB|MB|GB|TB))\s*(?:of|out of|/)\s*"
            r"([\d.,]+\s*(?:GB|TB))(?:\s*used)?",
            re.IGNORECASE,
        ),
        re.compile(
            r"(?:Đã dùng|Đã sử dụng)?\s*(\d+\s*%)\s*"
            r"(?:trong tổng số|trên tổng số|của|trên|of)\s*([\d.,]+\s*(?:GB|TB))",
            re.IGNORECASE,
        ),
    ]

    for text in pool:
        norm_text = re.sub(r"[\u00a0\u202f]+", " ", text or "")
        for rx in patterns_used_total:
            m = rx.search(norm_text)
            if m:
                used = _normalize_size_unit(m.group(1))
                total = _normalize_size_unit(m.group(2))
                return used, total

    for text in candidates:
        norm_text = re.sub(r"[\u00a0\u202f]+", " ", text or "")
        m = re.search(r"\b(15|30|100|200|400)\s*GB\b|\b(1|2|5|10|20|30)\s*TB\b", norm_text, re.IGNORECASE)
        if m:
            return "", _normalize_size_unit(m.group(0))

    return "", ""


def _parse_total_gb(total_storage: str) -> Optional[float]:
    if not total_storage:
        return None
    m = re.match(r"^([\d.,]+)\s*(GB|TB)$", total_storage.strip(), flags=re.IGNORECASE)
    if not m:
        return None
    val_str = m.group(1).replace(",", ".")
    try:
        val = float(val_str)
    except ValueError:
        return None
    unit = m.group(2).upper()
    return val * 1024.0 if unit == "TB" else val


def _detect_ai_tier_from_trusted_text(trusted_text: str) -> Optional[str]:
    low = trusted_text.lower()
    if "ai ultra" in low:
        return "Google AI Ultra"
    if "ai pro" in low:
        return "Google AI Pro"
    if "ai plus" in low:
        return "Google AI Plus"
    if "ai premium" in low:
        return "Google One AI Premium"
    if "gemini advanced" in low:
        return "Google AI Pro (Gemini Advanced)"
    return None


def _detect_storage_plan_name_from_card(card_text: str) -> Optional[str]:
    low = card_text.lower()
    if any(k in low for k in ("ai ultra", "ai pro", "ai plus", "ai premium")):
        return None
    if re.search(r"\b(lite|30\s*gb)\b", low):
        return "Google One Lite"
    if re.search(r"\b(basic|cơ bản|100\s*gb)\b", low):
        return "Google One Basic"
    if re.search(r"\b(standard|tiêu chuẩn|200\s*gb)\b", low):
        return "Google One Standard"
    if re.search(r"\b(premium|cao cấp|2\s*tb|5\s*tb|10\s*tb|20\s*tb|30\s*tb)\b", low):
        return "Google One Premium"
    return None


def classify_google_one_snapshots(
    profile_dir: str,
    profile_name: str,
    fallback_email: str,
    home_snap: Dict[str, Any],
    plans_snap: Optional[Dict[str, Any]] = None,
    settings_snap: Optional[Dict[str, Any]] = None,
    account_role: str = "Mail chính (u/0)",
) -> GoogleOneCheckResult:
    """
    Tổng hợp dữ liệu DOM từ `one.google.com/home?g1_landing_page=1` (và `/plans`, `/settings` nếu có)
    để trả về chính xác Gói AI hiện tại & Gói bộ nhớ cho từng mail.
    """
    now_str = datetime.now().strftime("%H:%M:%S %d/%m/%Y")

    email = (
        str(home_snap.get("accountEmail") or "")
        or str((plans_snap or {}).get("accountEmail") or "")
        or fallback_email
        or "Chưa xác định"
    )

    if home_snap.get("isSignedOut"):
        return GoogleOneCheckResult(
            profile_dir=profile_dir,
            profile_name=profile_name,
            email=fallback_email or "Chưa đăng nhập",
            account_role=account_role,
            ai_plan="Chưa đăng nhập",
            storage_plan="Chưa đăng nhập",
            plan_tier_code="logged_out",
            status="Đã đăng xuất / Hết phiên",
            checked_at=now_str,
        )

    all_storage_cands: List[str] = list(home_snap.get("storageCandidates") or [])
    if plans_snap:
        all_storage_cands.extend(plans_snap.get("storageCandidates") or [])

    used_storage, total_storage = extract_storage_usage(
        all_storage_cands,
        fallback_text=str(home_snap.get("mainTextSnippet") or ""),
    )

    current_cards: List[str] = list(home_snap.get("currentPlanCards") or [])
    if plans_snap:
        current_cards = list(plans_snap.get("currentPlanCards") or []) + current_cards

    if not total_storage and current_cards:
        _, card_total = extract_storage_usage(current_cards)
        if card_total:
            total_storage = card_total

    total_gb = _parse_total_gb(total_storage)
    usage_suffix = f" (Đã dùng {used_storage} / {total_storage})" if (used_storage and total_storage) else ""

    combined_hints_list: List[str] = list(home_snap.get("activePlanHints") or [])
    if settings_snap:
        combined_hints_list.extend(settings_snap.get("activePlanHints") or [])
        if settings_snap.get("mainTextSnippet"):
            combined_hints_list.append(str(settings_snap["mainTextSnippet"]))

    family_keywords = (
        "chia sẻ với gia đình",
        "dùng chung với gia đình",
        "người quản lý gia đình",
        "bộ nhớ gia đình",
        "shared with you",
        "shared by your family",
        "family manager",
        "family storage",
    )
    is_family_member = any(
        any(fk in hint.lower() for fk in family_keywords)
        for hint in combined_hints_list
    ) and not current_cards

    header_text = " | ".join(home_snap.get("headerBadges") or [])
    if plans_snap and plans_snap.get("headerBadges"):
        header_text += " | " + " | ".join(plans_snap.get("headerBadges") or [])

    detected_ai: Optional[str] = None
    detected_storage_tier: Optional[str] = None
    notes: List[str] = []

    for card in current_cards:
        notes.append(f"Thẻ gói hiện tại: {card[:180]}")
        if not detected_ai:
            detected_ai = _detect_ai_tier_from_trusted_text(card)
        if not detected_storage_tier:
            detected_storage_tier = _detect_storage_plan_name_from_card(card)

    if not detected_ai and header_text:
        detected_ai = _detect_ai_tier_from_trusted_text(header_text)

    if not detected_ai and not home_snap.get("isFreeHero"):
        for hint in (home_snap.get("activePlanHints") or []):
            cand_ai = _detect_ai_tier_from_trusted_text(hint)
            if cand_ai and (total_gb is None or total_gb > 15):
                detected_ai = cand_ai
                break

    trusted_bundle = " ".join(current_cards + [header_text]).lower()
    is_trial_active = any(
        kw in trusted_bundle
        for kw in ("dùng thử", "trial", "ưu đãi sinh viên", "student")
    )

    if detected_ai:
        ai_label = f"{detected_ai} (Dùng thử)" if is_trial_active and "dùng thử" not in detected_ai.lower() else detected_ai
        if is_family_member and "gia đình" not in ai_label.lower():
            ai_label = f"{ai_label} (Chia sẻ gia đình)"

        if total_storage:
            storage_label = f"{detected_ai} - {total_storage}{usage_suffix}"
        else:
            storage_label = f"Theo gói {detected_ai}"

        return GoogleOneCheckResult(
            profile_dir=profile_dir,
            profile_name=profile_name,
            email=email,
            account_role=account_role,
            ai_plan=ai_label,
            storage_plan=storage_label,
            used_storage=used_storage,
            total_storage=total_storage,
            plan_tier_code="ai_paid",
            is_family_shared=is_family_member,
            status="Hoàn tất (Có gói AI)",
            checked_at=now_str,
            raw_notes=notes,
        )

    if detected_storage_tier or (total_gb is not None and total_gb > 15.5):
        if is_family_member:
            ai_label = "Không có (Dùng gói gia đình)"
            base_storage = f"{total_storage} (Gia đình)" if total_storage else "Bộ nhớ gia đình"
        else:
            ai_label = "Không có"
            if detected_storage_tier and total_storage:
                base_storage = f"{detected_storage_tier} - {total_storage}"
            elif detected_storage_tier:
                base_storage = detected_storage_tier
            else:
                if total_gb == 30:
                    base_storage = f"Google One Lite - {total_storage}"
                elif total_gb == 100:
                    base_storage = f"Google One Basic - {total_storage}"
                elif total_gb == 200:
                    base_storage = f"Google One Standard - {total_storage}"
                else:
                    base_storage = f"Google One - {total_storage}"

        return GoogleOneCheckResult(
            profile_dir=profile_dir,
            profile_name=profile_name,
            email=email,
            account_role=account_role,
            ai_plan=ai_label,
            storage_plan=f"{base_storage}{usage_suffix}",
            used_storage=used_storage,
            total_storage=total_storage,
            plan_tier_code="storage_paid",
            is_family_shared=is_family_member,
            status="Hoàn tất (Gói bộ nhớ)",
            checked_at=now_str,
            raw_notes=notes,
        )

    if (total_gb is not None and total_gb <= 15.5) or home_snap.get("isFreeHero"):
        total_disp = total_storage or "15 GB"
        suffix = f" (Đã dùng {used_storage} / {total_disp})" if used_storage else ""
        return GoogleOneCheckResult(
            profile_dir=profile_dir,
            profile_name=profile_name,
            email=email,
            account_role=account_role,
            ai_plan="Không có (Miễn phí)",
            storage_plan=f"Miễn phí {total_disp}{suffix}",
            used_storage=used_storage,
            total_storage=total_disp,
            plan_tier_code="free",
            is_family_shared=False,
            status="Hoàn tất (Miễn phí)",
            checked_at=now_str,
            raw_notes=notes,
        )

    snippet_low = str(home_snap.get("mainTextSnippet") or "").lower()
    if "workspace" in snippet_low or "quản trị viên" in snippet_low or "administrator" in snippet_low:
        return GoogleOneCheckResult(
            profile_dir=profile_dir,
            profile_name=profile_name,
            email=email,
            account_role=account_role,
            ai_plan="Tài khoản Workspace (Quản trị viên quản lý)",
            storage_plan=f"{total_storage}{usage_suffix}" if total_storage else "Bộ nhớ Google Workspace",
            used_storage=used_storage,
            total_storage=total_storage,
            plan_tier_code="storage_paid" if total_storage else "unknown",
            status="Tài khoản Google Workspace",
            checked_at=now_str,
            raw_notes=notes,
        )

    return GoogleOneCheckResult(
        profile_dir=profile_dir,
        profile_name=profile_name,
        email=email,
        account_role=account_role,
        ai_plan="Không xác định rõ",
        storage_plan=f"{total_storage}{usage_suffix}" if total_storage else "Không đọc được dung lượng",
        used_storage=used_storage,
        total_storage=total_storage,
        plan_tier_code="unknown",
        status="Cần mở kiểm tra thủ công",
        checked_at=now_str,
        raw_notes=notes,
    )


def should_verify_plans_page(home_snap: Dict[str, Any]) -> bool:
    if home_snap.get("isSignedOut"):
        return False
    if home_snap.get("currentPlanCards"):
        return False

    _, total_storage = extract_storage_usage(
        list(home_snap.get("storageCandidates") or []),
        fallback_text=str(home_snap.get("mainTextSnippet") or ""),
    )
    total_gb = _parse_total_gb(total_storage)
    has_header_ai = bool(_detect_ai_tier_from_trusted_text(" ".join(home_snap.get("headerBadges") or [])))

    if home_snap.get("isFreeHero") and total_gb is not None and total_gb <= 15.5 and not has_header_ai:
        return False
    return True
