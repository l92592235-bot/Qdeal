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
                "a[href]",
                """els => els.map(e => {
                    const href = e.getAttribute('href') || '';
                    const ownCard = e.closest('[data-testid="product-card"], [data-deal-id], [data-asin], [role="listitem"]');
                    let container = ownCard;
                    if (!container) {
                        let node = e.parentElement;
                        for (let i = 0; i < 8 && node; i++) {
                            const dpLinks = node.querySelectorAll('a[href*="/dp/"], a[href*="/gp/product/"]');
                            const uniqueAsins = new Set(
                                Array.from(dpLinks)
                                    .map(x => ((x.getAttribute('href') || '').match(/\\/(?:dp|gp\\/product)\\/([A-Z0-9]{10})/i) || [])[1])
                                    .filter(Boolean)
                            );
                            if (uniqueAsins.size > 1) break;
                            const t = node.innerText || '';
                            if (t.includes('%') || t.includes('$')) {
                                container = node;
                                if (t.includes('%') && t.includes('$')) break;
                            }
                            node = node.parentElement;
                        }
                    }
                    const text = container ? (container.innerText || '') : '';
                    let title = '';
                    let image_url = '';
                    if (container) {
                        const titleEl = container.querySelector('[data-testid="product-card-title"], .a-truncate-full, .a-truncate-cut, span[class*="Title"]');
                        if (titleEl) title = (titleEl.innerText || titleEl.textContent || '').trim();
                        const imgEl = container.querySelector('img[src^="http"]');
                        if (imgEl) image_url = (imgEl.getAttribute('src') || '').trim();
                    }
                    return { href, text, title, image_url };
                })""",
            )
        except Exception:
            return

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
                    card_meta_by_asin[asin_clean] = {
                        "text": card_text,
                        "title": entry.get("title", ""),
                        "image_url": entry.get("image_url", ""),
                        "badge_pct": pct,
                    }
            else:
                unknown_discount.append(asin_clean)

    for url in urls_to_try:
        if len(high_discount) >= MAX_ITEMS_PER_RUN * 2:
            break
        print(f"[INFO] Navigating to {url} ...")
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except PlaywrightTimeoutError:
            print(f"[WARN] Timeout loading {url}; trying next source.")
            continue

        dismiss_soft_gate(page)
        try:
            page.wait_for_selector('a[href*="/dp/"]', timeout=12000)
        except PlaywrightTimeoutError:
            pass

        for filter_selector in [
            '[data-testid*="50"]',
            'button:has-text("50% off or more")',
            'a:has-text("50% off or more")',
            'span:has-text("50% off or more")',
        ]:
            try:
                fifty_filter = page.locator(filter_selector).first
                if fifty_filter.count() > 0 and fifty_filter.is_visible():
                    print("[INFO] Applying '50% off or more' filter on deals page...")
                    fifty_filter.click(timeout=3000)
                    time.sleep(3)
                    break
            except Exception:
                continue

        time.sleep(3)
        scan_current_viewport()

        for _ in range(12):
            if len(high_discount) >= MAX_ITEMS_PER_RUN * 2:
                break
            page.mouse.wheel(0, 1200)
            time.sleep(1.1)
            scan_current_viewport()
            for more_sel in ['button:has-text("View more deals")', 'a:has-text("View more deals")', 'button:has-text("Show more")']:
                try:
                    more_btn = page.locator(more_sel).first
                    if more_btn.count() > 0 and more_btn.is_visible():
                        more_btn.click(timeout=2000)
                        time.sleep(1.5)
                        scan_current_viewport()
                        break
                except Exception:
                    continue

        print(f"[INFO] Deals page scanned: title={page.title()!r} (total >=50% cards so far: {len(high_discount)})")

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
    return prioritized[:MAX_ITEMS_PER_RUN], card_meta_by_asin


def extract_product_title(page: Page) -> str | None:
    title = first_text(page, ["#productTitle", "#title span", "h1#title", "h1"])
    if not title:
        meta_title = None
        try:
            meta_title = page.locator('meta[name="title"]').first.get_attribute("content")
        except Exception:
            pass
        if meta_title:
            title = re.sub(r"^Amazon\.com:\s*", "", meta_title).strip()
    return title


def parse_loaded_product_page(page: Page, asin: str, title: str) -> dict[str, Any] | None:
    if not check_in_stock(page):
        print(f"[SKIP] {asin} is not In Stock.")
        return None

    deal_price_raw = first_text(
        page,
        [
            "#corePriceDisplay_desktop_feature_div .priceToPay .a-offscreen",
            "#apex_offerDisplay_desktop .priceToPay .a-offscreen",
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
            "#apex_offerDisplay_desktop .basisPrice .a-offscreen",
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


def scrape_product_details(
    page: Page,
    asin: str,
    browser: Browser | None = None,
    card_meta: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    product_url = f"https://www.amazon.com/dp/{asin}"
    print(f"[INFO] Checking ASIN {asin}: {product_url}")

    try:
        page.goto(product_url, wait_until="domcontentloaded", timeout=45000)
    except PlaywrightTimeoutError:
        print(f"[WARN] Timeout loading ASIN {asin}; trying fallback.")
        return build_goldbox_fallback(asin, card_meta)

    dismiss_soft_gate(page)

    try:
        page.wait_for_selector("#productTitle, #title, h1", timeout=7000)
    except PlaywrightTimeoutError:
        pass

    page_text = page.content()
    if "Type the characters you see in this image" in page_text or "api-services-support@amazon.com" in page_text:
        fallback_deal = build_goldbox_fallback(asin, card_meta)
        if fallback_deal:
            print(f"[INFO] Bot check on {asin}; using verified Goldbox deal-card fallback ({fallback_deal['discount_percent']}% off).")
            return fallback_deal
        print(f"[WARN] Amazon bot check encountered on ASIN {asin}; skipping.")
        return None

    title = extract_product_title(page)
    if title:
        return parse_loaded_product_page(page, asin, title)

    if "skip to main content" in body_snippet(page).lower():
        print(f"[INFO] Stripped header shell on {asin}; retrying in fresh session (/gp/product/{asin})...")
        time.sleep(1.5)
        if browser is not None:
            fresh_ctx: BrowserContext | None = None
            try:
                fresh_ctx = browser.new_context(
                    user_agent=random.choice(USER_AGENTS),
                    viewport={"width": 1366, "height": 768},
                    locale="en-US",
                    timezone_id="America/New_York",
                    extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
                )
                fresh_page = fresh_ctx.new_page()
                apply_stealth(fresh_ctx, fresh_page)
                try:
                    fresh_page.goto(
                        f"https://www.amazon.com/gp/product/{asin}?th=1&psc=1",
                        wait_until="domcontentloaded",
                        timeout=25000,
                    )
                    dismiss_soft_gate(fresh_page)
                    fresh_page.mouse.wheel(0, 350)
                    fresh_page.wait_for_selector("#productTitle, #title, h1", timeout=5000)
                except Exception:
                    pass
                fresh_title = extract_product_title(fresh_page)
                if fresh_title:
                    return parse_loaded_product_page(fresh_page, asin, fresh_title)
            finally:
                if fresh_ctx is not None:
                    try:
                        fresh_ctx.close()
                    except Exception:
                        pass
        else:
            try:
                page.goto(f"https://www.amazon.com/gp/product/{asin}?th=1&psc=1", wait_until="domcontentloaded", timeout=25000)
                dismiss_soft_gate(page)
                page.wait_for_selector("#productTitle, #title, h1", timeout=5000)
            except Exception:
                pass
            title = extract_product_title(page)
            if title:
                return parse_loaded_product_page(page, asin, title)

        fallback_deal = build_goldbox_fallback(asin, card_meta)
        if fallback_deal:
            print(f"[INFO] Using verified Goldbox deal-card fallback for {asin} ({fallback_deal['discount_percent']}% off).")
            return fallback_deal

    try:
        doc_title = page.title()
    except Exception:
        doc_title = ""
    print(f"[SKIP] Missing title for {asin} (page_title={doc_title!r}, body={body_snippet(page)!r}).")
    return None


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
            },
        )
        page = context.new_page()
        apply_stealth(context, page)

        try:
            candidates, card_meta_by_asin = collect_candidate_asins(page, seen_asins)
            webhook_sent_count = 0
            for idx, asin in enumerate(candidates, start=1):
                print(f"[INFO] Processing item {idx}/{len(candidates)}: {asin}")
                deal = scrape_product_details(page, asin, browser=browser, card_meta=card_meta_by_asin.get(asin))
                if deal:
                    sent_ok = send_telegram_deal(deal, browser=browser)
                    if sent_ok:
                        if MAKE_WEBHOOK_URL and webhook_sent_count < MAX_WEBHOOK_POSTS_PER_RUN:
                            if send_make_webhook_deal(deal):
                                webhook_sent_count += 1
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
