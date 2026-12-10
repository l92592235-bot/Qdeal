"""
Zero-Cost Amazon Affiliate Deal Sniper Bot
Scrapes amazon.com deals with Playwright (headless + stealth + random User-Agent),
filters for 50%+ discount & In Stock items (max 15 items per run, 10s delay),
prevents duplicates via sent_deals.json, and broadcasts Arabic alerts via Telegram sendPhoto.
"""

from __future__ import annotations

import base64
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
from playwright.sync_api import Browser, BrowserContext, Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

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
CHAT_ID = os.getenv("CHAT_ID", "").strip() or "[ضع_رابط_القناة_مثل_@your_deals_channel]"
AMAZON_TAG = os.getenv("AMAZON_TAG", "").strip() or "[ضع_كود_أمازون_هنا]"
MAKE_WEBHOOK_URL = os.getenv("MAKE_WEBHOOK_URL", "").strip()

MAX_ITEMS_PER_RUN = 15
MAX_WEBHOOK_POSTS_PER_RUN = 2
DELAY_SECONDS = 10
MIN_DISCOUNT_PERCENT = 50

DEALS_URL = "https://www.amazon.com/gp/goldbox"
SENT_DEALS_FILE = Path(__file__).resolve().parent / "sent_deals.json"

USER_AGENTS = [
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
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
    try:
        if page.locator("#productTitle").count() > 0:
            return
        body_lower = (page.inner_text("body", timeout=2000) or "").lower()
    except Exception:
        body_lower = ""

    is_interstitial = (
        "click the button below to continue shopping" in body_lower
        or "enter the characters you see below" in body_lower
        or page.locator('form[action*="validateCaptcha"]').count() > 0
    )
    if not is_interstitial:
        return

    for selector in [
        'form[action*="validateCaptcha"] button[type="submit"]',
        'button:has-text("Continue shopping")',
        'a:has-text("Continue shopping")',
        'input[value*="Continue"]',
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


def render_deal_card_image(deal: dict[str, Any], browser: Browser | None = None) -> bytes | None:
    if browser is None:
        return None

    try:
        img_resp = requests.get(
            deal["image_url"],
            timeout=20,
            headers={"User-Agent": random.choice(USER_AGENTS)},
        )
        if not img_resp.ok or not img_resp.content:
            return None
        content_type = (img_resp.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip()
        if not content_type.startswith("image/"):
            content_type = "image/jpeg"
        img_data_uri = f"data:{content_type};base64,{base64.b64encode(img_resp.content).decode('ascii')}"
    except Exception as exc:
        print(f"[WARN] Could not download image for poster ({exc}); using raw image URL.")
        return None

    discount = deal["discount_percent"]
    title_raw = deal["title"].strip()
    title_short = title_raw if len(title_raw) <= 68 else title_raw[:65].rstrip() + "..."
    safe_title = html.escape(title_short)
    new_price_str = f"${deal['deal_price']:.2f}"
    old_price_str = f"${deal['original_price']:.2f}"

    card_html = f"""<!DOCTYPE html>
<html lang="ar">
<head>
<meta charset="utf-8" />
<link rel="preconnect" href="https://fonts.googleapis.com" />
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
<link href="https://fonts.googleapis.com/css2?family=Cairo:wght@600;700;800&display=swap" rel="stylesheet" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ background: #ffffff; font-family: 'Cairo', 'DejaVu Sans', system-ui, sans-serif; }}
  #deal-card {{
    width: 1080px;
    height: 1140px;
    display: flex;
    flex-direction: column;
    background: #ffffff;
    overflow: hidden;
  }}
  .header {{
    height: 140px;
    background: linear-gradient(135deg, #0f172a 0%, #1e293b 100%);
    border-bottom: 6px solid #f59e0b;
    padding: 0 44px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    direction: ltr;
  }}
  .discount-badge {{
    background: linear-gradient(180deg, #ef4444 0%, #b91c1c 100%);
    color: #ffffff;
    font-size: 46px;
    font-weight: 800;
    padding: 12px 34px;
    border-radius: 22px;
    box-shadow: 0 6px 0 #7f1d1d;
    letter-spacing: -0.5px;
  }}
  .header-title {{
    direction: rtl;
    color: #fbbf24;
    font-size: 46px;
    font-weight: 800;
  }}
  .product-stage {{
    flex: 1;
    background: #ffffff;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 34px 56px;
  }}
  .product-stage img {{
    max-width: 940px;
    max-height: 620px;
    object-fit: contain;
  }}
  .footer {{
    height: 295px;
    background: linear-gradient(180deg, #0f172a 0%, #020617 100%);
    border-top: 6px solid #f59e0b;
    padding: 26px 48px;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: space-between;
    text-align: center;
  }}
  .product-title {{
    direction: ltr;
    color: #f8fafc;
    font-size: 27px;
    font-weight: 700;
    line-height: 1.35;
    max-width: 960px;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}
  .price-row {{
    direction: ltr;
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 34px;
  }}
  .new-price {{
    color: #34d399;
    font-size: 56px;
    font-weight: 800;
  }}
  .old-price {{
    color: #94a3b8;
    font-size: 36px;
    font-weight: 700;
    text-decoration: line-through;
    text-decoration-color: #ef4444;
    text-decoration-thickness: 4px;
  }}
  .save-pill {{
    direction: rtl;
    background: linear-gradient(180deg, #fbbf24 0%, #d97706 100%);
    color: #0f172a;
    font-size: 32px;
    font-weight: 800;
    padding: 8px 28px;
    border-radius: 16px;
    box-shadow: 0 4px 0 #92400e;
  }}
  .cta-note {{
    direction: rtl;
    color: #cbd5e1;
    font-size: 27px;
    font-weight: 700;
  }}
</style>
</head>
<body>
  <div id="deal-card">
    <div class="header">
      <div class="discount-badge">-{discount}%</div>
      <div class="header-title">🔥 عرض أمازون الحصري</div>
    </div>
    <div class="product-stage">
      <img src="{img_data_uri}" alt="Product" />
    </div>
    <div class="footer">
      <div class="product-title">{safe_title}</div>
      <div class="price-row">
        <span class="new-price">{new_price_str}</span>
        <span class="old-price">{old_price_str}</span>
        <span class="save-pill">وفّر {discount}%</span>
      </div>
      <div class="cta-note">👇 اضغط على الزر بالأسفل للشراء المباشر</div>
    </div>
  </div>
</body>
</html>"""

    poster_page: Page | None = None
    try:
        poster_page = browser.new_page(viewport={"width": 1080, "height": 1140}, device_scale_factor=1)
        poster_page.set_content(card_html, wait_until="load", timeout=15000)
        try:
            poster_page.evaluate("() => document.fonts ? document.fonts.ready : Promise.resolve()")
        except Exception:
            pass
        poster_page.wait_for_timeout(300)
        return poster_page.locator("#deal-card").screenshot(type="png")
    except Exception as exc:
        print(f"[WARN] Chromium poster rendering failed ({exc}); using raw image URL.")
        return None
    finally:
        if poster_page is not None:
            try:
                poster_page.close()
            except Exception:
                pass


def send_telegram_deal(deal: dict[str, Any], browser: Browser | None = None) -> bool:
    if "[ضع_" in TELEGRAM_TOKEN or "[ضع_" in CHAT_ID:
        print("[WARN] TELEGRAM_TOKEN or CHAT_ID placeholder is still set. Skipping Telegram API call.")
        return False

    safe_title = html.escape(deal["title"])
    old_price = deal["original_price"]
    new_price = deal["deal_price"]
    discount = deal["discount_percent"]

    caption = (
        f"🔥 <b>عرض أمازون الحصري — خصم {discount}%</b>\n\n"
        f"📦 <b>{safe_title}</b>\n\n"
        f"💰 <b>السعر القديم:</b> <s>${old_price:.2f}</s>   |   "
        f"✅ <b>السعر الجديد:</b> <b>${new_price:.2f}</b>\n"
        f"📉 <b>نسبة الخصم:</b> {discount}%\n\n"
        f"👇 <b>اضغط على الزر بالأسفل للشراء المباشر</b>"
    )

    reply_markup = {
        "inline_keyboard": [
            [
                {
                    "text": f"🛒 اطلب العرض الآن — خصم {discount}% 🔥",
                    "url": deal["affiliate_link"],
                }
            ]
        ]
    }

    api_url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto"
    poster_bytes = render_deal_card_image(deal, browser=browser)

    try:
        if poster_bytes:
            resp = requests.post(
                api_url,
                data={
                    "chat_id": CHAT_ID,
                    "caption": caption,
                    "parse_mode": "HTML",
                    "reply_markup": json.dumps(reply_markup),
                },
                files={"photo": (f"{deal['asin']}.png", poster_bytes, "image/png")},
                timeout=30,
            )
        else:
            resp = requests.post(
                api_url,
                json={
                    "chat_id": CHAT_ID,
                    "photo": deal["image_url"],
                    "caption": caption,
                    "parse_mode": "HTML",
                    "reply_markup": reply_markup,
                },
                timeout=30,
            )
        data = resp.json()
        if resp.ok and data.get("ok"):
            print(f"[SENT] Telegram photo card + button sent for ASIN {deal['asin']} ({discount}% off).")
            return True
        print(f"[ERROR] Telegram API error ({resp.status_code}): {data}")
        return False
    except requests.RequestException as exc:
        print(f"[ERROR] Telegram request failed: {exc}")
        return False


def send_make_webhook_deal(deal: dict[str, Any]) -> bool:
    if not MAKE_WEBHOOK_URL.startswith("http"):
        return False

    old_price = deal["original_price"]
    new_price = deal["deal_price"]
    discount = deal["discount_percent"]

    plain_caption = (
        f"🔥 عرض أمازون الحصري — خصم {discount}%\n\n"
        f"📦 {deal['title']}\n\n"
        f"💰 السعر القديم: ${old_price:.2f}\n"
        f"✅ السعر الجديد: ${new_price:.2f}\n"
        f"📉 نسبة الخصم: {discount}%\n\n"
        f"🛒 رابط الشراء المباشر:\n"
        f"{deal['affiliate_link']}"
    )

    payload = {
        "asin": deal["asin"],
        "title": deal["title"],
        "image_url": deal["image_url"],
        "deal_price": f"{new_price:.2f}",
        "original_price": f"{old_price:.2f}",
        "discount_percent": discount,
        "affiliate_link": deal["affiliate_link"],
        "caption": plain_caption,
    }

    try:
        resp = requests.post(MAKE_WEBHOOK_URL, json=payload, timeout=20)
        if resp.ok:
            print(f"[SENT] Make.com webhook triggered for ASIN {deal['asin']} (Facebook Page).")
            return True
        print(f"[WARN] Make.com webhook returned {resp.status_code}: {resp.text[:160]}")
        return False
    except requests.RequestException as exc:
        print(f"[WARN] Make.com webhook request failed: {exc}")
        return False


def build_goldbox_fallback(asin: str, card: dict[str, Any] | None) -> dict[str, Any] | None:
    if not card:
        return None
    card_text = card.get("text", "")
    lower = card_text.lower()
    blocked_phrases = [
        "currently unavailable",
        "out of stock",
        "100% claimed",
        "waitlist",
        "see price in cart",
        "when you buy",
        "up to ",
    ]
    if any(phrase in lower for phrase in blocked_phrases):
        return None

    pct = card.get("badge_pct")
    if not isinstance(pct, int) or pct < MIN_DISCOUNT_PERCENT:
        return None

    image_url = (card.get("image_url") or "").strip()
    if not image_url.startswith("http") or "sprite" in image_url.lower() or "transparent-pixel" in image_url.lower():
        return None

    prices: list[float] = []
    for raw_p in re.findall(r"\$\s*(\d{1,4}(?:,\d{3})*(?:\.\d{2})?)", card_text):
        val = parse_price(raw_p)
        if val is not None and val not in prices:
            prices.append(val)
    if not prices:
        return None

    deal_price = min(prices)
    higher_prices = [p for p in prices if p > deal_price]
    original_price = max(higher_prices) if higher_prices else round(deal_price / (1 - pct / 100), 2)
    if original_price <= deal_price:
        return None

    discount_percent = round(((original_price - deal_price) / original_price) * 100)
    if discount_percent < MIN_DISCOUNT_PERCENT:
        return None

    title = (card.get("title") or "").strip()
    if len(title) < 8:
        for line in card_text.splitlines():
            clean_line = " ".join(line.split()).strip()
            if (
                len(clean_line) >= 12
                and "$" not in clean_line
                and "% off" not in clean_line.lower()
                and "limited time deal" not in clean_line.lower()
                and "typical price" not in clean_line.lower()
                and "list price" not in clean_line.lower()
            ):
                title = clean_line
                break
    if len(title) < 8:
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


def collect_candidate_asins(page: Page, seen_asins: set[str]) -> tuple[list[str], dict[str, dict[str, Any]]]:
    urls_to_try = [DEALS_URL]
    if "goldbox" in DEALS_URL:
        urls_to_try.append("https://www.amazon.com/deals")

    high_discount: list[str] = []
    unknown_discount: list[str] = []
    card_meta_by_asin: dict[str, dict[str, Any]] = {}
    visited_in_scan: set[str] = set()

    def scan_current_viewport() -> None:
        try:
            card_entries: list[dict[str, str]] = page.eval_on_selector_all(
                "a
