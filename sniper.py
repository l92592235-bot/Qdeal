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
from io import BytesIO
from pathlib import Path
from typing import Any

import requests

try:
    from PIL import Image, ImageDraw, ImageFont  # type: ignore
except ImportError:
    Image = ImageDraw = ImageFont = None  # type: ignore

try:
    import arabic_reshaper  # type: ignore
    from bidi.algorithm import get_display  # type: ignore
except ImportError:
    arabic_reshaper = None  # type: ignore
    get_display = None  # type: ignore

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


ARABIC_FONT_CACHE = Path("/tmp/Tajawal-Bold.ttf")
TAJAWAL_FONT_URL = "https://github.com/google/fonts/raw/main/ofl/tajawal/Tajawal-Bold.ttf"


def _load_font(size: int, arabic: bool = False) -> Any:
    if ImageFont is None:
        return None

    candidates: list[str] = []
    if arabic:
        candidates.extend(
            [
                "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf",
                "/usr/share/fonts/truetype/noto/NotoKufiArabic-Regular.ttf",
                "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
                str(ARABIC_FONT_CACHE),
            ]
        )
    else:
        candidates.extend(
            [
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
                "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            ]
        )

    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue

    if arabic and not ARABIC_FONT_CACHE.is_file():
        try:
            font_resp = requests.get(TAJAWAL_FONT_URL, timeout=10)
            if font_resp.ok and len(font_resp.content) > 10000:
                ARABIC_FONT_CACHE.write_bytes(font_resp.content)
                return ImageFont.truetype(str(ARABIC_FONT_CACHE), size)
        except Exception:
            pass

    if not arabic:
        return _load_font(size, arabic=True) if ARABIC_FONT_CACHE.is_file() else ImageFont.load_default()
    return None


def _shape_arabic(text: str) -> str | None:
    if arabic_reshaper is None or get_display is None:
        return None
    try:
        return get_display(arabic_reshaper.reshape(text))
    except Exception:
        return None


def render_deal_card_image(deal: dict[str, Any]) -> bytes | None:
    if Image is None or ImageDraw is None or ImageFont is None:
        return None

    try:
        img_resp = requests.get(
            deal["image_url"],
            timeout=20,
            headers={"User-Agent": random.choice(USER_AGENTS)},
        )
        if not img_resp.ok or not img_resp.content:
            return None
        product_img = Image.open(BytesIO(img_resp.content))
    except Exception as exc:
        print(f"[WARN] Could not download image for poster ({exc}); using raw image URL.")
        return None

    try:
        if product_img.mode in ("RGBA", "LA") or (product_img.mode == "P" and "transparency" in product_img.info):
            rgba = product_img.convert("RGBA")
            white_bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            product_img = Image.alpha_composite(white_bg, rgba).convert("RGB")
        else:
            product_img = product_img.convert("RGB")

        card_w, card_h = 1080, 1160
        canvas = Image.new("RGB", (card_w, card_h), (255, 255, 255))
        draw = ImageDraw.Draw(canvas)

        header_h = 142
        draw.rectangle([(0, 0), (card_w, header_h)], fill=(15, 23, 42))
        draw.rectangle([(0, header_h), (card_w, header_h + 6)], fill=(245, 158, 11))

        font_arabic_lg = _load_font(48, arabic=True)
        font_arabic_sm = _load_font(30, arabic=True)
        font_latin_lg = _load_font(54, arabic=False)
        font_latin_md = _load_font(34, arabic=False)
        font_latin_sm = _load_font(28, arabic=False)

        discount = deal["discount_percent"]
        badge_text = f"-{discount}%"
        draw.rounded_rectangle([(44, 32), (240, 110)], radius=22, fill=(220, 38, 38))
        bb = draw.textbbox((0, 0), badge_text, font=font_latin_lg)
        bw, bh = bb[2] - bb[0], bb[3] - bb[1]
        draw.text((44 + (196 - bw) / 2, 32 + (78 - bh) / 2 - 4), badge_text, font=font_latin_lg, fill=(255, 255, 255))

        ar_header = _shape_arabic("عرض أمازون الحصري") if font_arabic_lg is not None else None
        if ar_header and font_arabic_lg is not None:
            hb = draw.textbbox((0, 0), ar_header, font=font_arabic_lg)
            hw, hh = hb[2] - hb[0], hb[3] - hb[1]
            draw.text(
                (275 + (760 - hw) / 2, (header_h - hh) / 2 - 6),
                ar_header,
                font=font_arabic_lg,
                fill=(251, 191, 36),
            )
        else:
            en_header = "AMAZON EXCLUSIVE DEAL"
            hb = draw.textbbox((0, 0), en_header, font=font_latin_md)
            hw, hh = hb[2] - hb[0], hb[3] - hb[1]
            draw.text(
                (275 + (760 - hw) / 2, (header_h - hh) / 2 - 4),
                en_header,
                font=font_latin_md,
                fill=(251, 191, 36),
            )

        max_img_w, max_img_h = 940, 640
        pw, ph = product_img.size
        scale = min(max_img_w / max(pw, 1), max_img_h / max(ph, 1))
        new_w, new_h = max(1, int(pw * scale)), max(1, int(ph * scale))
        resized = product_img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        img_x = (card_w - new_w) // 2
        img_y = header_h + 24 + (670 - new_h) // 2
        canvas.paste(resized, (img_x, img_y))

        footer_y = 856
        draw.rectangle([(0, footer_y), (card_w, footer_y + 5)], fill=(245, 158, 11))
        draw.rectangle([(0, footer_y + 5), (card_w, card_h)], fill=(15, 23, 42))

        title_raw = deal["title"].strip()
        title_short = title_raw if len(title_raw) <= 52 else title_raw[:49].rstrip() + "..."
        tb = draw.textbbox((0, 0), title_short, font=font_latin_sm)
        tw = tb[2] - tb[0]
        draw.text(((card_w - tw) / 2, footer_y + 34), title_short, font=font_latin_sm, fill=(248, 250, 252))

        new_price_str = f"${deal['deal_price']:.2f}"
        old_price_str = f"${deal['original_price']:.2f}"
        save_label = _shape_arabic(f"وفّر {discount}%") if font_arabic_sm is not None else None

        np_box = draw.textbbox((0, 0), new_price_str, font=font_latin_lg)
        op_box = draw.textbbox((0, 0), old_price_str, font=font_latin_md)
        np_w = np_box[2] - np_box[0]
        op_w = op_box[2] - op_box[0]
        pill_w = 210
        gap = 36
        total_row_w = np_w + gap + op_w + gap + pill_w
        start_x = (card_w - total_row_w) / 2
        row_y = footer_y + 112

        draw.text((start_x, row_y), new_price_str, font=font_latin_lg, fill=(52, 211, 153))

        op_x = start_x + np_w + gap
        op_y = row_y + 12
        draw.text((op_x, op_y), old_price_str, font=font_latin_md, fill=(148, 163, 184))
        strike_y = op_y + (op_box[3] - op_box[1]) // 2 + 2
        draw.line([(op_x - 6, strike_y), (op_x + op_w + 6, strike_y)], fill=(239, 68, 68), width=4)

        pill_x = op_x + op_w + gap
        draw.rounded_rectangle([(pill_x, row_y + 4), (pill_x + pill_w, row_y + 62)], radius=16, fill=(245, 158, 11))
        if save_label and font_arabic_sm is not None:
            sb = draw.textbbox((0, 0), save_label, font=font_arabic_sm)
            sw, sh = sb[2] - sb[0], sb[3] - sb[1]
            draw.text((pill_x + (pill_w - sw) / 2, row_y + 4 + (58 - sh) / 2 - 4), save_label, font=font_arabic_sm, fill=(15, 23, 42))
        else:
            en_save = f"SAVE {discount}%"
            sb = draw.textbbox((0, 0), en_save, font=font_latin_sm)
            sw, sh = sb[2] - sb[0], sb[3] - sb[1]
            draw.text((pill_x + (pill_w - sw) / 2, row_y + 4 + (58 - sh) / 2 - 2), en_save, font=font_latin_sm, fill=(15, 23, 42))

        ar_cta = _shape_arabic("اضغط على الزر بالأسفل للشراء المباشر") if font_arabic_sm is not None else None
        if ar_cta and font_arabic_sm is not None:
            cb = draw.textbbox((0, 0), ar_cta, font=font_arabic_sm)
            cw = cb[2] - cb[0]
            draw.text(((card_w - cw) / 2, footer_y + 225), ar_cta, font=font_arabic_sm, fill=(203, 213, 225))
        else:
            en_cta = "Tap the button below to buy on Amazon"
            cb = draw.textbbox((0, 0), en_cta, font=font_latin_sm)
            cw = cb[2] - cb[0]
            draw.text(((card_w - cw) / 2, footer_y + 228), en_cta, font=font_latin_sm, fill=(203, 213, 225))

        out = BytesIO()
        canvas.save(out, format="PNG", optimize=True)
        return out.getvalue()
    except Exception as exc:
        print(f"[WARN] Poster rendering failed ({exc}); using raw image URL.")
        return None


def send_telegram_deal(deal: dict[str, Any]) -> bool:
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
    poster_bytes = render_deal_card_image(deal)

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

        for _ in range(8):
            page.mouse.wheel(0, 1800)
            time.sleep(1.5)
            try:
                more_btn = page.get_by_text("View more deals", exact=False).first
                if more_btn.count() > 0 and more_btn.is_visible():
                    more_btn.click(timeout=2000)
                    time.sleep(2)
            except Exception:
                pass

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

    if not title and "skip to main content" in body_snippet(page).lower():
        print(f"[INFO] Stripped header shell on {asin}; waiting 5s and retrying /gp/product/{asin}...")
        time.sleep(5)
        try:
            page.goto(f"https://www.amazon.com/gp/product/{asin}?th=1&psc=1", wait_until="load", timeout=45000)
            dismiss_soft_gate(page)
            page.wait_for_selector("#productTitle, #title, h1", timeout=7000)
        except Exception:
            pass
        title = first_text(page, ["#productTitle", "#title span", "h1#title", "h1"])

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
            webhook_sent_count = 0
            for idx, asin in enumerate(candidates, start=1):
                print(f"[INFO] Processing item {idx}/{len(candidates)}: {asin}")
                deal = scrape_product_details(page, asin)
                if deal:
                    sent_ok = send_telegram_deal(deal)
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
