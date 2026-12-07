"""
Zero-Cost Amazon Affiliate Deal Sniper Bot
Scrapes amazon.com deals with Playwright (headless + stealth + random User-Agent),
filters for 50%+ discount & In Stock items (max 15 items per run, 10s delay),
prevents duplicates via sent_deals.json, and broadcasts Arabic alerts via Telegram sendPhoto.
"""

from __future__ import annotations

import html
import json
import os
import random
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from playwright.sync_api import BrowserContext, Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

try:
    from playwright_stealth import stealth_sync  # type: ignore
except ImportError:
    stealth_sync = None

try:
    from playwright_stealth import Stealth  # type: ignore
except ImportError:
    Stealth = None


# ==============================================================================
# Configuration (Supports GitHub Secrets / Env Vars + Local Placeholders)
# ==============================================================================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip() or "[ضع_التوكن_هنا]"
CHAT_ID = os.getenv("CHAT_ID", "").strip() or "[ضع_رابط_القناة_مثل_@qatar_deals_radar]"
AMAZON_TAG = os.getenv("AMAZON_TAG", "").strip() or "[ضع_كود_أمازون_هنا]"

MAX_ITEMS_PER_RUN = 15
DELAY_SECONDS = 10
MIN_DISCOUNT_PERCENT = 50

DEALS_URL = "https://www.amazon.com/gp/goldbox"
SENT_DEALS_FILE = Path(__file__).resolve().parent / "sent_deals.json"

USER_AGENTS = [
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
]

ASIN_PATTERN = re.compile(r"(?:/dp/|/gp/product/)([A-Z0-9]{10})")
DISCOUNT_BADGE_PATTERN = re.compile(r"(?:(\d{1,2})\s*%\s*off|-(\d{1,2})\s*%)", re.IGNORECASE)


def load_sent_deals() -> dict[str, Any]:
    if not SENT_DEALS_FILE.exists():
        return {"sent_asins": [], "deals": {}}
    try:
        with SENT_DEALS_FILE.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return {"sent_asins": list(dict.fromkeys(data)), "deals": {}}
        if isinstance(data, dict):
            data.setdefault("sent_asins", [])
            data.setdefault("deals", {})
            return data
    except (json.JSONDecodeError, OSError) as exc:
        print(f"[WARN] Could not read sent_deals.json ({exc}); starting fresh.")
    return {"sent_asins": [], "deals": {}}


def save_sent_deals(store: dict[str, Any]) -> None:
    tmp_path = SENT_DEALS_FILE.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=2)
    tmp_path.replace(SENT_DEALS_FILE)


def apply_stealth(context: BrowserContext, page: Page) -> None:
    context.add_init_script(
        """
        Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
        Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
        Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
        window.chrome = window.chrome || { runtime: {} };
        """
    )
    if stealth_sync is not None:
        stealth_sync(page)
    elif Stealth is not None:
        Stealth().apply_stealth_sync(page)


def dismiss_soft_gate(page: Page) -> None:
    for selector in [
        'button:has-text("Continue shopping")',
        'a:has-text("Continue shopping")',
        'input[value*="Continue"]',
        'form[action*="validateCaptcha"] button[type="submit"]',
    ]:
        try:
            btn = page.locator(selector).first
            if btn.count() > 0 and btn.is_visible():
                print("[INFO] Dismissing Amazon soft-gate ('Continue shopping')...")
                btn.click(timeout=4000)
                page.wait_for_load_state("domcontentloaded", timeout=15000)
                time.sleep(2)
                return
        except Exception:
            continue


def body_snippet(page: Page) -> str:
    try:
        raw = page.inner_text("body", timeout=2000)
        return " ".join(raw.split())[:140]
    except Exception:
        return ""


def parse_price(raw_text: str | None) -> float | None:
    if not raw_text:
        return None
    cleaned = raw_text.replace(",", "").strip()
    match = re.search(r"(\d+(?:\.\d{1,2})?)", cleaned)
    if not match:
        return None
    try:
        val = float(match.group(1))
        return val if val > 0 else None
    except ValueError:
        return None


def first_text(page: Page, selectors: list[str]) -> str | None:
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            if locator.count() > 0:
                text = locator.inner_text(timeout=3000).strip()
                if text:
                    return text
        except Exception:
            continue
    return None


def extract_image_url(page: Page) -> str | None:
    image_selectors = [
        "#landingImage",
        "#imgBlkFront",
        "#main-image-container img",
        "img[data-old-hires]",
    ]
    for selector in image_selectors:
        try:
            loc = page.locator(selector).first
            if loc.count() == 0:
                continue
            hi_res = loc.get_attribute("data-old-hires")
            if hi_res and hi_res.startswith("http"):
                return hi_res
            dynamic = loc.get_attribute("data-a-dynamic-image")
            if dynamic:
                try:
                    img_map = json.loads(dynamic)
                    if isinstance(img_map, dict) and img_map:
                        best_url = max(img_map.items(), key=lambda kv: kv[1][0] * kv[1][1])[0]
                        if best_url.startswith("http"):
                            return best_url
                except Exception:
                    pass
            src = loc.get_attribute("src")
            if src and src.startswith("http"):
                return src
        except Exception:
            continue

    try:
        og_img = page.locator('meta[property="og:image"]').first.get_attribute("content")
        if og_img and og_img.startswith("http"):
            return og_img
    except Exception:
        pass
    return None


def check_in_stock(page: Page) -> bool:
    availability_text = (first_text(page, ["#availability span", "#availability", "#outOfStock"]) or "").lower()
    unavailable_phrases = [
        "currently unavailable",
        "out of stock",
        "temporarily out of stock",
        "unavailable",
    ]
    if any(phrase in availability_text for phrase in unavailable_phrases):
        return False

    if "in stock" in availability_text:
        return True

    try:
        add_btn = page.locator("#add-to-cart-button").first
        if add_btn.count() > 0 and add_btn.is_visible() and add_btn.is_enabled():
            return True
    except Exception:
        pass
    return False


def build_affiliate_link(asin: str) -> str:
    return f"https://amazon.com/dp/{asin}?tag={AMAZON_TAG}"


def send_telegram_deal(deal: dict[str, Any]) -> bool:
    if "[ضع_" in TELEGRAM_TOKEN or "[ضع_" in CHAT_ID:
        print("[WARN] TELEGRAM_TOKEN or CHAT_ID placeholder is still set. Skipping Telegram API call.")
        return False

    safe_title = html.escape(deal["title"])
    safe_link = html.escape(deal["affiliate_link"])
    old_price = deal["original_price"]
    new_price = deal["deal_price"]
    discount = deal["discount_percent"]

    caption = (
        f"🔥 <b>عرض أمازون الحصري — خصم {discount}%</b>\n\n"
        f"📦 <b>{safe_title}</b>\n\n"
        f"💰 <b>السعر القديم:</b> <s>${old_price:.2f}</s>\n"
        f"✅ <b>السعر الجديد:</b> <b>${new_price:.2f}</b>\n"
        f"📉 <b>نسبة الخصم:</b> {discount}%\n\n"
        f"🛒 <b>رابط الشراء المباشر:</b>\n"
        f"{safe_link}"
    )

    api_url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto"
    payload = {
        "chat_id": CHAT_ID,
        "photo": deal["image_url"],
        "caption": caption,
        "parse_mode": "HTML",
    }

    try:
        resp = requests.post(api_url, json=payload, timeout=30)
        data = resp.json()
        if resp.ok and data.get("ok"):
            print(f"[SENT] Telegram photo sent for ASIN {deal['asin']} ({discount}% off).")
            return True
        print(f"[ERROR] Telegram API error ({resp.status_code}): {data}")
        return False
    except requests.RequestException as exc:
        print(f"[ERROR] Telegram request failed: {exc}")
        return False


def collect_candidate_asins(page: Page, seen_asins: set[str]) -> list[str]:
    urls_to_try = [DEALS_URL]
    if "goldbox" in DEALS_URL:
        urls_to_try.append("https://www.amazon.com/deals")

    high_discount: list[str] = []
    unknown_discount: list[str] = []
    visited_in_scan: set[str] = set()

    for url in urls_to_try:
        if len(high_discount) >= MAX_ITEMS_PER_RUN:
            break
        print(f"[INFO] Navigating to {url} ...")
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except PlaywrightTimeoutError:
            print(f"[WARN] Timeout loading {url}; trying next source.")
            continue

        dismiss_soft_gate(page)
        try:
            page.wait_for_selector('a[href*="/dp/"]', timeout=10000)
        except PlaywrightTimeoutError:
            pass

        try:
            fifty_filter = page.get_by_text("50% off or more", exact=False).first
            if fifty_filter.count() > 0 and fifty_filter.is_visible():
                print("[INFO] Applying '50% off or more' filter on deals page...")
                fifty_filter.click(timeout=3000)
                time.sleep(3)
        except Exception:
            pass

        time.sleep(DELAY_SECONDS)

        for _ in range(4):
            page.mouse.wheel(0, 1600)
            time.sleep(2)

        print(f"[INFO] Deals page loaded: title={page.title()!r}")

        card_entries: list[dict[str, str]] = page.eval_on_selector_all(
            "a[href]",
            """els => els.map(e => {
                const href = e.getAttribute('href') || '';
                let node = e.parentElement;
                let text = '';
                for (let i = 0; i < 6 && node; i++) {
                    const t = node.innerText || '';
                    if (t.includes('%') || t.includes('$')) {
                        text = t;
                        if (t.includes('%') && t.includes('$')) break;
                    }
                    node = node.parentElement;
                }
                return { href, text };
            })""",
        )

        for entry in card_entries:
            match = ASIN_PATTERN.search(entry.get("href", ""))
            if not match:
                continue
            asin_clean = match.group(1).upper()
            if asin_clean in seen_asins or asin_clean in visited_in_scan:
                continue
            visited_in_scan.add(asin_clean)

            card_text = entry.get("text", "")
            badge_match = DISCOUNT_BADGE_PATTERN.search(card_text)
            if badge_match:
                pct = int(badge_match.group(1) or badge_match.group(2))
                if pct >= MIN_DISCOUNT_PERCENT:
                    high_discount.append(asin_clean)
            else:
                unknown_discount.append(asin_clean)

        if not high_discount and not unknown_discount:
            html_content = page.content()
            for match in ASIN_PATTERN.finditer(html_content):
                asin_clean = match.group(1).upper()
                if asin_clean not in seen_asins and asin_clean not in visited_in_scan:
                    visited_in_scan.add(asin_clean)
                    unknown_discount.append(asin_clean)

    prioritized = high_discount + unknown_discount
    print(
        f"[INFO] Found {len(high_discount)} cards >= {MIN_DISCOUNT_PERCENT}% off "
        f"and {len(unknown_discount)} unbadged ASINs (capping at {MAX_ITEMS_PER_RUN})."
    )
    return prioritized[:MAX_ITEMS_PER_RUN]


def scrape_product_details(page: Page, asin: str) -> dict[str, Any] | None:
    product_url = f"https://www.amazon.com/dp/{asin}"
    print(f"[INFO] Checking ASIN {asin}: {product_url}")

    try:
        page.goto(product_url, wait_until="domcontentloaded", timeout=45000)
    except PlaywrightTimeoutError:
        print(f"[WARN] Timeout loading ASIN {asin}; skipping.")
        return None

    dismiss_soft_gate(page)

    try:
        page.wait_for_selector("#productTitle, #title, h1", timeout=7000)
    except PlaywrightTimeoutError:
        pass

    page_text = page.content()
    if "Type the characters you see in this image" in page_text or "api-services-support@amazon.com" in page_text:
        print(f"[WARN] Amazon bot check encountered on ASIN {asin}; skipping.")
        return None

    title = first_text(page, ["#productTitle", "#title span", "h1#title", "h1"])
    if not title:
        meta_title = None
        try:
            meta_title = page.locator('meta[name="title"]').first.get_attribute("content")
        except Exception:
            pass
        if meta_title:
            title = re.sub(r"^Amazon\.com:\s*", "", meta_title).strip()

    if not title:
        try:
            doc_title = page.title()
        except Exception:
            doc_title = ""
        print(f"[SKIP] Missing title for {asin} (page_title={doc_title!r}, body={body_snippet(page)!r}).")
        return None

    if not check_in_stock(page):
        print(f"[SKIP] {asin} is not In Stock.")
        return None

    deal_price_raw = first_text(
        page,
        [
            "#corePriceDisplay_desktop_feature_div .priceToPay .a-offscreen",
            "#corePrice_feature_div .a-price .a-offscreen",
            ".apexPriceToPay .a-offscreen",
            "#priceblock_dealprice",
            "#priceblock_ourprice",
            ".a-price .a-offscreen",
        ],
    )
    deal_price = parse_price(deal_price_raw)
    if deal_price is None:
        whole = first_text(page, ["#corePriceDisplay_desktop_feature_div .a-price-whole", ".a-price-whole"])
        frac = first_text(page, ["#corePriceDisplay_desktop_feature_div .a-price-fraction", ".a-price-fraction"]) or "00"
        if whole:
            deal_price = parse_price(f"{whole.rstrip('.')}.{frac}")

    original_price_raw = first_text(
        page,
        [
            "#corePriceDisplay_desktop_feature_div .basisPrice .a-offscreen",
            "#corePriceDisplay_desktop_feature_div .a-text-price .a-offscreen",
            "[data-a-strike='true'] .a-offscreen",
            ".basisPrice .a-offscreen",
            ".a-price.a-text-price .a-offscreen",
            "#listPrice",
            "#priceblock_saleprice",
        ],
    )
    original_price = parse_price(original_price_raw)

    if deal_price is not None and (original_price is None or original_price <= deal_price):
        savings_text = first_text(
            page,
            [
                "#corePriceDisplay_desktop_feature_div .savingsPercentage",
                ".savingsPercentage",
            ],
        )
        if savings_text:
            pct_match = re.search(r"(\d{1,2})\s*%", savings_text)
            if pct_match:
                pct_val = int(pct_match.group(1))
                if 1 <= pct_val < 99:
                    original_price = round(deal_price / (1 - pct_val / 100), 2)

    if deal_price is None or original_price is None or original_price <= deal_price:
        print(f"[SKIP] {asin} missing valid deal/original price pair (deal={deal_price}, orig={original_price}).")
        return None

    discount_percent = round(((original_price - deal_price) / original_price) * 100)
    if discount_percent < MIN_DISCOUNT_PERCENT:
        print(f"[SKIP] {asin} discount is {discount_percent}% (< {MIN_DISCOUNT_PERCENT}%).")
        return None

    image_url = extract_image_url(page)
    if not image_url:
        print(f"[SKIP] {asin} missing product image URL.")
        return None

    return {
        "asin": asin,
        "title": title,
        "image_url": image_url,
        "deal_price": deal_price,
        "original_price": original_price,
        "discount_percent": discount_percent,
        "in_stock": True,
        "affiliate_link": build_affiliate_link(asin),
    }


def main() -> None:
    store = load_sent_deals()
    if not SENT_DEALS_FILE.exists():
        save_sent_deals(store)
    seen_asins = set(store.get("sent_asins", []))
    user_agent = random.choice(USER_AGENTS)
    print(f"[INFO] Starting Amazon Deal Sniper Bot | Loaded {len(seen_asins)} sent ASINs | UA={user_agent[:45]}...")

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ],
        )
        context = browser.new_context(
            user_agent=user_agent,
            viewport={"width": 1366, "height": 768},
            locale="en-US",
            timezone_id="America/New_York",
            extra_http_headers={
                "Accept-Language": "en-US,en;q=0.9",
                "Referer": "https://www.amazon.com/gp/goldbox",
            },
        )
        page = context.new_page()
        apply_stealth(context, page)

        try:
            candidates = collect_candidate_asins(page, seen_asins)
            for idx, asin in enumerate(candidates, start=1):
                print(f"[INFO] Processing item {idx}/{len(candidates)}: {asin}")
                deal = scrape_product_details(page, asin)
                if deal:
                    sent_ok = send_telegram_deal(deal)
                    if sent_ok:
                        store["sent_asins"].append(asin)
                        store["deals"][asin] = {
                            "title": deal["title"],
                            "deal_price": deal["deal_price"],
                            "original_price": deal["original_price"],
                            "discount_percent": deal["discount_percent"],
                            "affiliate_link": deal["affiliate_link"],
                            "sent_at": datetime.now(timezone.utc).isoformat(),
                        }
                        save_sent_deals(store)

                if idx < len(candidates):
                    print(f"[INFO] Waiting {DELAY_SECONDS}s before next request...")
                    time.sleep(DELAY_SECONDS)
        finally:
            context.close()
            browser.close()

    print("[DONE] Sniper run complete.")


if __name__ == "__main__":
    main()
        
