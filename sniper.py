"""Zero-Cost Amazon Affiliate Deal Sniper Bot"""
from __future__ import annotations
import base64, html, json, os, random, re, time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
import requests
from playwright.sync_api import sync_playwright

try: from playwright_stealth import stealth_sync as _ss  # type: ignore
except ImportError: _ss = None
try: from playwright_stealth import Stealth as _St  # type: ignore
except ImportError: _St = None

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip() or "[ضع_التوكن_هنا]"
CHAT_ID = os.getenv("CHAT_ID", "").strip() or "[ضع_رابط_القناة_مثل_@your_deals_channel]"
AMAZON_TAG = os.getenv("AMAZON_TAG", "").strip() or "[ضع_كود_أمازون_هنا]"
MAKE_WEBHOOK_URL = os.getenv("MAKE_WEBHOOK_URL", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
MAX_ITEMS, MAX_WEBHOOK, DELAY, MIN_DISC = 15, 2, 10, 50
DEALS_URL = "https://www.amazon.com/gp/goldbox"
SHIP = "شحن مباشر إلى قطر"
SENT_FILE = Path(__file__).resolve().parent / "sent_deals.json"
UAS = [f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{v}.0.0.0 Safari/537.36" for v in (131, 130, 129)]
ASIN_RE = re.compile(r"(?:/dp/|/gp/product/)([A-Z0-9]{10})")
BADGE_RE = re.compile(r"(?:(\d{1,2})\s*%\s*off|-(\d{1,2})\s*%)", re.I)
RATE_RE = re.compile(r"(\d(?:\.\d)?)\s*(?:out of|من)\s*5", re.I)
REV_RE = re.compile(r"([\d,]+)")

def load_sent():
 with suppress(Exception):
  if SENT_FILE.exists():
   d = json.loads(SENT_FILE.read_text("utf-8"))
   if isinstance(d, list): return {"sent_asins": list(dict.fromkeys(d)), "deals": {}}
   if isinstance(d, dict): return {"sent_asins": d.get("sent_asins", []), "deals": d.get("deals", {})}
 return {"sent_asins": [], "deals": {}}

def save_sent(s):
 t = SENT_FILE.with_suffix(".json.tmp")
 t.write_text(json.dumps(s, ensure_ascii=False, indent=2), "utf-8")
 t.replace(SENT_FILE)

def new_ctx(br, ua=None):
 ctx = br.new_context(user_agent=ua or random.choice(UAS), viewport={"width": 1366, "height": 768}, locale="en-US", timezone_id="America/New_York", extra_http_headers={"Accept-Language": "en-US,en;q=0.9"})
 ctx.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined});window.chrome=window.chrome||{runtime:{}};")
 pg = ctx.new_page()
 if _ss: _ss(pg)
 elif _St: _St().apply_stealth_sync(pg)
 return ctx, pg

def dismiss_gate(pg):
 bl = ""
 with suppress(Exception):
  if pg.locator("#productTitle").count() > 0: return
  bl = (pg.inner_text("body", timeout=2000) or "").lower()
 if "continue shopping" not in bl and "characters you see" not in bl and pg.locator('form[action*="validateCaptcha"]').count() == 0: return
 for sel in ['form[action*="validateCaptcha"] button[type="submit"]', 'button:has-text("Continue shopping")', 'a:has-text("Continue shopping")']:
  with suppress(Exception):
   b = pg.locator(sel).first
   if b.count() > 0 and b.is_visible():
    b.click(timeout=4000)
    pg.wait_for_load_state("domcontentloaded", timeout=15000)
    time.sleep(2)
    return

def body_snip(pg):
 with suppress(Exception): return " ".join((pg.inner_text("body", timeout=2000) or "").split())[:120]
 return ""

def parse_price(raw):
 m = re.search(r"(\d+(?:\.\d{1,2})?)", raw.replace(",", "")) if raw else None
 with suppress(ValueError):
  v = float(m.group(1)) if m else 0.0
  return v if v > 0 else None
 return None

def first_txt(pg, sels):
 for s in sels:
  with suppress(Exception):
   loc = pg.locator(s).first
   if loc.count() > 0 and (t := loc.inner_text(timeout=2500).strip()): return t
 return None

def get_img(pg):
 for sel in ["#landingImage", "#main-image-container img", "img[data-old-hires]"]:
  with suppress(Exception):
   loc = pg.locator(sel).first
   if loc.count() == 0: continue
   if (hi := loc.get_attribute("data-old-hires")) and hi.startswith("http"): return hi
   if dyn := loc.get_attribute("data-a-dynamic-image"):
    m = json.loads(dyn)
    if isinstance(m, dict) and m and (best := max(m.items(), key=lambda kv: kv[1][0] * kv[1][1])[0]).startswith("http"): return best
   if (src := loc.get_attribute("src")) and src.startswith("http"): return src
 with suppress(Exception):
  og = pg.locator('meta[property="og:image"]').first.get_attribute("content")
  return og if og and og.startswith("http") else None
 return None

def get_rating(pg):
 raw = first_txt(pg, ["#acrPopover .a-icon-alt", "#averageCustomerReviews .a-icon-alt", 'span[data-hook="rating-out-of-text"]', "span.a-icon-alt"])
 if not raw:
  with suppress(Exception): raw = pg.locator("#acrPopover").first.get_attribute("title") or ""
 m = RATE_RE.search(raw or "")
 mc = REV_RE.search(first_txt(pg, ["#acrCustomerReviewText", '[data-hook="total-review-count"]']) or "")
 return (m.group(1) if m else ""), (mc.group(1) if mc else "")

def in_stock(pg):
 av = (first_txt(pg, ["#availability span", "#availability", "#outOfStock"]) or "").lower()
 if "unavailable" in av or "out of stock" in av: return False
 if "in stock" in av: return True
 with suppress(Exception):
  b = pg.locator("#add-to-cart-button").first
  return b.count() > 0 and b.is_visible() and b.is_enabled()
 return False

def make_deal(asin, title, img, disc, rt="", rc=""):
 return {"asin": asin, "title": title, "arabic_title": title, "arabic_summary": "", "image_url": img, "discount_percent": disc, "rating": rt, "review_count": rc, "affiliate_link": f"https://amazon.com/dp/{asin}?tag={AMAZON_TAG}"}

def arabicize_deal(title):
 if not GEMINI_API_KEY: return title, ""
 body = {"model": "gemini-helium", "store": False, "system_instruction": "لخّص منتج أمازون كـ JSON فيه title (اسم عربي قصير حتى 8 كلمات مع الماركة) و benefit (فائدة بسطر واحد بدون أسعار أو إيموجي).", "input": title, "generation_config": {"thinking_level": "minimal"}, "response_format": {"type": "text", "mime_type": "application/json", "schema": {"type": "object", "properties": {"title": {"type": "string"}, "benefit": {"type": "string"}}, "required": ["title", "benefit"]}}}
 try:
  r = requests.post("https://generativelanguage.googleapis.com/v1beta/interactions", headers={"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}, json=body, timeout=15)
  if not r.ok: return title, ""
  data = r.json()
  txt = data.get("output_text") if isinstance(data.get("output_text"), str) else ""
  if not txt:
   for st in reversed(data.get("steps") or []):
    if st.get("type") == "model_output":
     cs = st.get("content") or []
     txt = "".join(c.get("text", "") for c in cs if isinstance(c, dict) and c.get("type") == "text") if isinstance(cs, list) else (st.get("text") or "")
     if txt: break
  if not txt:
   for out in reversed(data.get("outputs") or []):
    if isinstance(out, dict) and out.get("text"): txt = out["text"]; break
  p = json.loads(txt) if txt else {}
  return str(p.get("title") or "").strip() or title, str(p.get("benefit") or "").strip()
 except Exception as e:
  print(f"[WARN] Gemini: {e}")
  return title, ""

def build_caption(deal, tg=True):
 d, at, sm, rt, rc = deal["discount_percent"], deal["arabic_title"], deal["arabic_summary"], deal["rating"], deal["review_count"]
 h = f"🔥 <b>عرض أمازون الحصري — خصم {d}%</b>" if tg else f"🔥 عرض أمازون الحصري — خصم {d}%"
 t = f"📍 <b>{html.escape(at)}</b>" if tg else f"📍 {at}"
 lines = [h, t] + ([html.escape(sm) if tg else sm] if sm else [])
 if rt: lines.append(f"⭐ التقييم: {rt} من 5 ({rc} تقييم)" if rc else f"⭐ التقييم: {rt} من 5")
 lines += [f"✈️ الشحن: {SHIP}", f"💡 السعر مخفّض بنسبة {d}% — اضغط للتحقق من السعر الحالي"]
 if not tg: lines += ["", f"🛒 {deal['affiliate_link']}"]
 return "\n".join(lines)

def render_poster(deal, br):
 if not br: return None
 uri = None
 with suppress(Exception):
  r = requests.get(deal["image_url"], timeout=20, headers={"User-Agent": random.choice(UAS)})
  if r.ok and r.content:
   ct = (r.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip()
   uri = f"data:{ct if ct.startswith('image/') else 'image/jpeg'};base64,{base64.b64encode(r.content).decode('ascii')}"
 if not uri: return None
 d = deal["discount_percent"]
 css = "*{box-sizing:border-box;margin:0;padding:0}#c{width:1080px;height:1080px;display:flex;flex-direction:column;background:#fff;font-family:Cairo,sans-serif}.h{height:150px;background:#0f172a;border-bottom:8px solid #f59e0b;padding:0 48px;display:flex;align-items:center;justify-content:space-between}.b{direction:rtl;background:#dc2626;color:#fff;font:800 46px/1 Cairo,sans-serif;padding:16px 36px;border-radius:20px}.ht{direction:rtl;color:#fbbf24;font:800 48px Cairo,sans-serif}.s{flex:1;display:flex;align-items:center;justify-content:center;padding:56px}.s img{max-width:940px;max-height:800px;object-fit:contain}"
 doc = f'<!DOCTYPE html><html><head><meta charset="utf-8"/><link href="https://fonts.googleapis.com/css2?family=Cairo:wght@700;800&display=swap" rel="stylesheet"/><style>{css}</style></head><body><div id="c"><div class="h"><div class="b">خصم {d}%</div><div class="ht">عرض أمازون الحصري</div></div><div class="s"><img src="{uri}"/></div></div></body></html>'
 p = None
 try:
  p = br.new_page(viewport={"width": 1080, "height": 1080}, device_scale_factor=1)
  p.set_content(doc, wait_until="load", timeout=15000)
  with suppress(Exception): p.evaluate("() => document.fonts ? document.fonts.ready : Promise.resolve()")
  p.wait_for_timeout(300)
  return p.locator("#c").screenshot(type="png")
 except Exception: return None
 finally:
  if p:
   with suppress(Exception): p.close()

def send_telegram(deal, br):
 if "[ضع_" in TELEGRAM_TOKEN or "[ضع_" in CHAT_ID: return print("[WARN] Missing TELEGRAM_TOKEN/CHAT_ID.") or False
 cap = build_caption(deal, True)
 mk = {"inline_keyboard": [[{"text": "🛒 اضغط هنا للتحقق من السعر والطلب", "url": deal["affiliate_link"]}]]}
 url, png = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto", render_poster(deal, br)
 try:
  if png: r = requests.post(url, data={"chat_id": CHAT_ID, "caption": cap, "parse_mode": "HTML", "reply_markup": json.dumps(mk)}, files={"photo": (f"{deal['asin']}.png", png, "image/png")}, timeout=30)
  else: r = requests.post(url, json={"chat_id": CHAT_ID, "photo": deal["image_url"], "caption": cap, "parse_mode": "HTML", "reply_markup": mk}, timeout=30)
  if r.ok and r.json().get("ok"): print(f"[SENT] Telegram {deal['asin']} ({deal['discount_percent']}%)."); return True
  print(f"[ERROR] Telegram {r.status_code}: {r.text[:140]}")
 except requests.RequestException as e: print(f"[ERROR] Telegram: {e}")
 return False

def send_webhook(deal):
 if not MAKE_WEBHOOK_URL.startswith("http"): return False
 pl = {k: deal[k] for k in ("asin", "title", "arabic_title", "arabic_summary", "image_url", "discount_percent", "rating", "review_count", "affiliate_link")} | {"shipping": SHIP, "caption": build_caption(deal, False)}
 try:
  r = requests.post(MAKE_WEBHOOK_URL, json=pl, timeout=20)
  if r.ok: print(f"[SENT] Webhook {deal['asin']}."); return True
  print(f"[WARN] Webhook {r.status_code}: {r.text[:120]}")
 except requests.RequestException as e: print(f"[WARN] Webhook: {e}")
 return False

def card_fallback(asin, card):
 if not card: return None
 txt, low = card.get("text", ""), card.get("text", "").lower()
 if any(p in low for p in ["unavailable", "out of stock", "100% claimed", "waitlist", "price in cart", "when you buy", "up to "]): return None
 pct, img = card.get("badge_pct"), (card.get("image_url") or "").strip()
 if not isinstance(pct, int) or pct < MIN_DISC or not img.startswith("http") or "sprite" in img.lower() or "transparent-pixel" in img.lower(): return None
 prices = list(dict.fromkeys(v for rp in re.findall(r"\$\s*(\d{1,4}(?:,\d{3})*(?:\.\d{2})?)", txt) if (v := parse_price(rp))))
 if not prices: return None
 dp = min(prices)
 hi = [p for p in prices if p > dp]
 op = max(hi) if hi else round(dp / (1 - pct / 100), 2)
 disc = round(((op - dp) / op) * 100) if op > dp else 0
 if disc < MIN_DISC: return None
 title = (card.get("title") or "").strip()
 if len(title) < 8:
  for ln in txt.splitlines():
   cl = " ".join(ln.split()).strip()
   if len(cl) >= 12 and "$" not in cl and "% off" not in cl.lower() and not any(k in cl.lower() for k in ["limited time", "typical price", "list price"]): title = cl; break
 rm = RATE_RE.search(txt)
 return make_deal(asin, title, img, disc, rm.group(1) if rm else "") if len(title) >= 8 else None

def collect_asins(pg, seen):
 urls = [DEALS_URL] + (["https://www.amazon.com/deals"] if "goldbox" in DEALS_URL else [])
 high, unk, meta, vis = [], [], {}, set()
 js = """els=>els.map(e=>{const h=e.getAttribute('href')||'';let b=e.closest('[data-testid="product-card"],[data-deal-id],[data-asin],[role="listitem"]');if(!b){let n=e.parentElement;for(let i=0;i<8&&n;i++){const u=new Set([...n.querySelectorAll('a[href*="/dp/"],a[href*="/gp/product/"]')].map(x=>((x.getAttribute('href')||'').match(/\\/(?:dp|gp\\/product)\\/([A-Z0-9]{10})/i)||[])[1]).filter(Boolean));if(u.size>1)break;const t=n.innerText||'';if(t.includes('%')||t.includes('$')){b=n;if(t.includes('%')&&t.includes('$'))break;}n=n.parentElement;}}const te=b&&b.querySelector('[data-testid="product-card-title"],.a-truncate-full,.a-truncate-cut,span[class*="Title"]'),ie=b&&b.querySelector('img[src^="http"]');return{h,text:b?(b.innerText||''):'',title:te?(te.innerText||te.textContent||'').trim():'',image_url:ie?(ie.getAttribute('src')||'').trim():''};})"""
 def scan():
  ents = []
  with suppress(Exception): ents = pg.eval_on_selector_all("a[href]", js)
  for ent in ents:
   if not (m := ASIN_RE.search(ent.get("h", ""))): continue
   a = m.group(1).upper()
   if a in seen or a in vis: continue
   vis.add(a)
   txt = ent.get("text", "")
   if bm := BADGE_RE.search(txt):
    pct = int(bm.group(1) or bm.group(2))
    if pct >= MIN_DISC: high.append(a); meta[a] = {"text": txt, "title": ent.get("title", ""), "image_url": ent.get("image_url", ""), "badge_pct": pct}
   else: unk.append(a)
 for url in urls:
  if len(high) >= MAX_ITEMS * 2: break
  print(f"[INFO] Scanning {url}")
  try: pg.goto(url, wait_until="domcontentloaded", timeout=60000)
  except Exception: continue
  dismiss_gate(pg)
  with suppress(Exception): pg.wait_for_selector('a[href*="/dp/"]', timeout=12000)
  for fs in ['[data-testid*="50"]', 'button:has-text("50% off or more")', 'a:has-text("50% off or more")']:
   with suppress(Exception):
    fl = pg.locator(fs).first
    if fl.count() > 0 and fl.is_visible(): fl.click(timeout=3000); time.sleep(3); break
  time.sleep(3); scan()
  for _ in range(12):
   if len(high) >= MAX_ITEMS * 2: break
   pg.mouse.wheel(0, 1200); time.sleep(1.1); scan()
   for ms in ['button:has-text("View more deals")', 'a:has-text("View more deals")', 'button:has-text("Show more")']:
    with suppress(Exception):
     mb = pg.locator(ms).first
     if mb.count() > 0 and mb.is_visible(): mb.click(timeout=2000); time.sleep(1.5); scan(); break
  if not high and not unk:
   for m in ASIN_RE.finditer(pg.content()):
    if (a := m.group(1).upper()) not in seen and a not in vis: vis.add(a); unk.append(a)
 print(f"[INFO] Found {len(high)} cards >= {MIN_DISC}%, {len(unk)} unbadged.")
 return (high + unk)[:MAX_ITEMS], meta

def get_title(pg):
 if t := first_txt(pg, ["#productTitle", "#title span", "h1#title", "h1"]): return t
 with suppress(Exception):
  if mt := pg.locator('meta[name="title"]').first.get_attribute("content"): return re.sub(r"^Amazon\.com:\s*", "", mt).strip()
 return None

def parse_prod(pg, asin, title):
 if not in_stock(pg): return print(f"[SKIP] {asin} out of stock.") or None
 cp, ax = "#corePriceDisplay_desktop_feature_div", "#apex_offerDisplay_desktop"
 dp = parse_price(first_txt(pg, [f"{cp} .priceToPay .a-offscreen", f"{ax} .priceToPay .a-offscreen", "#corePrice_feature_div .a-price .a-offscreen", ".apexPriceToPay .a-offscreen", ".a-price .a-offscreen"]))
 if dp is None and (w := first_txt(pg, [f"{cp} .a-price-whole", ".a-price-whole"])):
  dp = parse_price(f"{w.rstrip('.')}.{first_txt(pg, [f'{cp} .a-price-fraction', '.a-price-fraction']) or '00'}")
 op = parse_price(first_txt(pg, [f"{cp} .basisPrice .a-offscreen", f"{cp} .a-text-price .a-offscreen", f"{ax} .basisPrice .a-offscreen", "[data-a-strike='true'] .a-offscreen", ".basisPrice .a-offscreen", ".a-price.a-text-price .a-offscreen", "#listPrice"]))
 if dp and (not op or op <= dp):
  sav = first_txt(pg, [f"{cp} .savingsPercentage", ".savingsPercentage"])
  if (pm := re.search(r"(\d{1,2})\s*%", sav) if sav else None) and 1 <= int(pm.group(1)) < 99: op = round(dp / (1 - int(pm.group(1)) / 100), 2)
 if not dp or not op or op <= dp: return print(f"[SKIP] {asin} prices ({dp},{op}).") or None
 disc = round(((op - dp) / op) * 100)
 if disc < MIN_DISC: return print(f"[SKIP] {asin} {disc}%.") or None
 if not (img := get_img(pg)): return print(f"[SKIP] {asin} no img.") or None
 return make_deal(asin, title, img, disc, *get_rating(pg))

def scrape_deal(pg, asin, br, card):
 print(f"[INFO] Checking {asin}")
 try: pg.goto(f"https://www.amazon.com/dp/{asin}", wait_until="domcontentloaded", timeout=40000)
 except Exception: return card_fallback(asin, card)
 dismiss_gate(pg)
 with suppress(Exception): pg.wait_for_selector("#productTitle, #title, h1", timeout=6000)
 txt = pg.content()
 if "characters you see in this image" in txt or "api-services-support@amazon.com" in txt:
  if fb := card_fallback(asin, card): print(f"[INFO] Fallback {asin} ({fb['discount_percent']}%).")
  return fb
 if t := get_title(pg): return parse_prod(pg, asin, t)
 if "skip to main content" in body_snip(pg).lower():
  print(f"[INFO] Stripped shell {asin}; retrying...")
  time.sleep(1.5)
  if br:
   ctx = None
   try:
    ctx, fp = new_ctx(br)
    with suppress(Exception):
     fp.goto(f"https://www.amazon.com/gp/product/{asin}?th=1&psc=1", wait_until="domcontentloaded", timeout=25000)
     dismiss_gate(fp); fp.mouse.wheel(0, 350); fp.wait_for_selector("#productTitle, #title, h1", timeout=5000)
    if ft := get_title(fp): return parse_prod(fp, asin, ft)
   finally:
    if ctx:
     with suppress(Exception): ctx.close()
  if fb := card_fallback(asin, card): print(f"[INFO] Goldbox fallback {asin} ({fb['discount_percent']}%)."); return fb
 return print(f"[SKIP] No title {asin} ({body_snip(pg)!r}).") or None

def main():
 store = load_sent()
 if not SENT_FILE.exists(): save_sent(store)
 seen, ua = set(store.get("sent_asins", [])), random.choice(UAS)
 print(f"[INFO] Sniper | Sent:{len(seen)} | Gemini:{'on' if GEMINI_API_KEY else 'off'}")
 with sync_playwright() as p:
  br = p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled", "--no-sandbox", "--disable-dev-shm-usage"])
  ctx, pg = new_ctx(br, ua)
  try:
   cands, cmeta = collect_asins(pg, seen)
   wh = 0
   for i, asin in enumerate(cands, start=1):
    print(f"[INFO] {i}/{len(cands)}: {asin}")
    deal = scrape_deal(pg, asin, br, cmeta.get(asin))
    if deal:
     deal["arabic_title"], deal["arabic_summary"] = arabicize_deal(deal["title"])
     if send_telegram(deal, br):
      if MAKE_WEBHOOK_URL and wh < MAX_WEBHOOK and send_webhook(deal): wh += 1
      store["sent_asins"].append(asin)
      store["deals"][asin] = {"title": deal["title"], "arabic_title": deal["arabic_title"], "discount_percent": deal["discount_percent"], "affiliate_link": deal["affiliate_link"], "sent_at": datetime.now(timezone.utc).isoformat()}
      save_sent(store)
    if i < len(cands): time.sleep(DELAY)
  finally: ctx.close(); br.close()
 print("[DONE] Complete.")

if __name__ == "__main__":
 main()
