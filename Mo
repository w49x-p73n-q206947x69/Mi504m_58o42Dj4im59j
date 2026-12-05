# -*- coding: utf-8 -*-
import os
import time
import html
import json
import logging
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import requests
from requests.adapters import HTTPAdapter

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
CHAT_ID = os.environ.get("CHAT_ID", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SOL_STATE_FILE = os.path.join(BASE_DIR, "solana_radar_state.json")

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "").strip() or "gemini-3.1-flash-lite-preview"
GEMINI_FALLBACK_MODELS = [
    "gemini-2.5-flash-lite",
    "gemini-3-flash-preview",
]

DEXSCREENER_BOOSTS_URL = "https://api.dexscreener.com/token-boosts/top/v1"
DEXSCREENER_PROFILES_URL = "https://api.dexscreener.com/token-profiles/latest/v1"
DEXSCREENER_TOKENS_URL = "https://api.dexscreener.com/latest/dex/tokens"
RUGCHECK_REPORT_URL = "https://api.rugcheck.xyz/v1/tokens"

# معايير الفلترة الصارمة لاصطياد الجواهر الصغيرة بأمان
SOL_BANKROLL_USD = 100.0
SINGLE_BET_USD = 20.0
MIN_LIQUIDITY_USD = 18_000.0     # حد أدنى للسيولة لتجنب التلاعب الفوري
MAX_MARKET_CAP_USD = 2_500_000.0  # عملات صغيرة قابلة لتحقيق 10x إلى 100x
MIN_VOL_5M_USD = 4_000.0          # نشاط سيولة حي في آخر 5 دقائق
MIN_VOL_1H_USD = 25_000.0         # زخم تداول قوي في آخر ساعة
MIN_BUY_PRESSURE_PCT = 62.0       # نسبة صفقات الشراء مقابل البيع (دخول محافظ ذكية)
MAX_TOKEN_AGE_HOURS = 72.0        # عملات حديثة الانطلاق (أقل من 3 أيام)
ALERT_COOLDOWN_SEC = 6 * 3600     # عدم تكرار تنبيه نفس العملة خلال 6 ساعات

# كلمات محظورة أخلاقياً
BLOCKED_KEYWORDS = (
    "porn", "nsfw", "xxx", "sexy", "bet", "casino", "gambl", "poker",
    "weed", "cannabis", "vodka", "beer", "wine", "lend", "borrow"
)

try:
    CAIRO_TZ = ZoneInfo("Africa/Cairo")
except Exception:
    CAIRO_TZ = timezone(timedelta(hours=2))

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("SolanaWhaleRadar")

SESSION = requests.Session()
SESSION.trust_env = False
SESSION.mount("https://", HTTPAdapter(pool_connections=30, pool_maxsize=30, max_retries=2))
SESSION.headers.update({"User-Agent": "SolanaWhaleGemsRadar/1.0"})


def load_sol_state():
    if os.path.exists(SOL_STATE_FILE):
        try:
            with open(SOL_STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"alerted_tokens": {}}


def save_sol_state(state):
    now_ts = int(time.time())
    cleaned = {
        k: v for k, v in state.get("alerted_tokens", {}).items()
        if (now_ts - int(v)) < 48 * 3600
    }
    state["alerted_tokens"] = cleaned
    try:
        with open(SOL_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log.warning(f"تعذر حفظ حالة رادار سولانا: {e}")


def send_telegram(text):
    if not TELEGRAM_TOKEN or not CHAT_ID:
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    try:
        r = SESSION.post(
            url,
            json={
                "chat_id": CHAT_ID,
                "text": text[:4000],
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        return r.ok
    except Exception as e:
        log.warning(f"فشل إرسال تليجرام: {e}")
        return False


def format_micro_price(price):
    if price <= 0:
        return "0"
    if price < 0.000001:
        return f"{price:.10f}"
    if price < 0.0001:
        return f"{price:.8f}"
    if price < 0.01:
        return f"{price:.6f}"
    return f"{price:.4f}"


def is_ethically_clean(name, symbol):
    combined = f"{name} {symbol}".lower()
    return not any(kw in combined for kw in BLOCKED_KEYWORDS)


def fetch_candidate_solana_addresses():
    """جلب أحدث العملات الصاعدة والمدعومة بالسيولة على شبكة Solana من DexScreener."""
    addresses = []
    for endpoint in (DEXSCREENER_BOOSTS_URL, DEXSCREENER_PROFILES_URL):
        try:
            r = SESSION.get(endpoint, timeout=12)
            if r.ok:
                items = r.json()
                if isinstance(items, list):
                    for it in items:
                        if str(it.get("chainId", "")).lower() == "solana":
                            addr = str(it.get("tokenAddress", "")).strip()
                            if addr and addr not in addresses:
                                addresses.append(addr)
        except Exception as e:
            log.warning(f"تعذر الجلب من {endpoint}: {e}")
    return addresses[:60]


def fetch_dexscreener_pairs(addresses):
    """جلب بيانات التداول والسيولة الحية وحركة المحافظ لمجموعات من 30 عملة."""
    pairs_found = []
    for i in range(0, len(addresses), 30):
        chunk = ",".join(addresses[i:i + 30])
        try:
            r = SESSION.get(f"{DEXSCREENER_TOKENS_URL}/{chunk}", timeout=12)
            if r.ok:
                data = r.json()
                pairs = data.get("pairs") or []
                if isinstance(pairs, list):
                    pairs_found.extend(pairs)
        except Exception as e:
            log.warning(f"خطأ في قراءة أزواج DexScreener: {e}")
    return pairs_found


def check_rugcheck_safety(mint_address):
    """فحص أمان العقد الذكي على Solana عبر RugCheck لاستبعاد النصب والاحتيال."""
    try:
        r = SESSION.get(f"{RUGCHECK_REPORT_URL}/{mint_address}/report/summary", timeout=10)
        if not r.ok:
            return False, "تعذر التحقق من العقد", 0

        rep = r.json()
        score = int(rep.get("score", 9999))
        risks = rep.get("risks") or []

        critical_flags = []
        for risk in risks:
            r_name = str(risk.get("name", ""))
            r_level = str(risk.get("level", "")).lower()
            low_name = r_name.lower()
            if "mint" in low_name or "freeze" in low_name or "single holder" in low_name or r_level == "danger":
                critical_flags.append(r_name)

        if critical_flags:
            return False, f"مخاطر عقد حرجة: {', '.join(critical_flags[:2])}", score

        # RugCheck يعطي تقييماً رقمياً أقل كلما كان العقد أكثر أماناً
        if score > 1500:
            return False, f"درجة خطورة مرتفعة ({score})", score

        safety_label = "ممتاز (عقد نظيف وسيولة آمنة)" if score <= 400 else f"جيد مقبول (مؤشر المخاطرة: {score})"
        return True, safety_label, score
    except Exception:
        return False, "فشل الاتصال بخادم RugCheck", 9999


def analyze_with_gemini_quick(gem):
    """تحليل سريع بالذكاء الاصطناعي لفرصة الجوهرة وخطة سحب رأس المال."""
    if not GEMINI_API_KEY:
        return (
            f"تدفق شراء محافظ نشط بنسبة {gem['buy_pct_1h']:.0f}% خلال الساعة الأخيرة "
            f"مع سيولة {gem['liquidity_usd']:,.0f}$ وقيمة سوقية صغيرة تسمح بمضاعفات قوية."
        )

    prompt = f"""
أنت محلل مخاطر متخصص في عملات شبكة Solana الصغيرة (Micro-Cap Gems).
اكتب قراءة سريعة من سطرين بالعربية لفرصة عملة {gem['symbol']} ({gem['name']}):
- السعر: {gem['price_str']}$ | القيمة السوقية: {gem['mc_usd']:,.0f}$ | السيولة: {gem['liquidity_usd']:,.0f}$
- حجم التداول (5د / 1س): {gem['vol_5m']:,.0f}$ / {gem['vol_1h']:,.0f}$
- نسبة صفقات الشراء آخر ساعة: {gem['buy_pct_1h']:.1f}% ({gem['buys_1h']} شراء مقابل {gem['sells_1h']} بيع)
- فحص الأمان (RugCheck): {gem['safety_note']}
أرجع JSON فقط: {{"read_ar": "قراءة مختصرة وواضحة للمحافظ والمخاطرة"}}
"""
    headers = {"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
    }
    for model in ([GEMINI_MODEL] + GEMINI_FALLBACK_MODELS):
        if not model:
            continue
        try:
            r = SESSION.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                headers=headers,
                json=payload,
                timeout=15,
            )
            if r.ok:
                txt = r.json()["candidates"][0]["content"]["parts"][0]["text"].strip().strip("`")
                if txt.lower().startswith("json"):
                    txt = txt[4:].strip()
                data = json.loads(txt)
                if isinstance(data, dict) and data.get("read_ar"):
                    return str(data["read_ar"]).strip()
        except Exception:
            continue
    return "تدفق شراء قوي من المحافظ الذكية مع اجتياز فحص أمان العقد."


def main():
    state = load_sol_state()
    alerted = state.setdefault("alerted_tokens", {})
    now_ts = int(time.time())
    now_ms = now_ts * 1000

    log.info("🚀 بدء دورة رادار محافظ وعملات Solana المستقل...")
    addresses = fetch_candidate_solana_addresses()
    if not addresses:
        log.info("لم يتم العثور على عملات مرشحة في هذه الدورة.")
        return

    raw_pairs = fetch_dexscreener_pairs(addresses)
    best_by_token = {}

    for p in raw_pairs:
        if str(p.get("chainId", "")).lower() != "solana":
            continue
        base_tok = p.get("baseToken") or {}
        quote_tok = p.get("quoteToken") or {}
        mint = str(base_tok.get("address", "")).strip()
        symbol = str(base_tok.get("symbol", "")).strip()
        name = str(base_tok.get("name", symbol)).strip()
        quote_sym = str(quote_tok.get("symbol", "")).upper()

        if not mint or not symbol or quote_sym not in ("SOL", "USDC", "USDT"):
            continue
        if (now_ts - int(alerted.get(mint, 0))) < ALERT_COOLDOWN_SEC:
            continue
        if not is_ethically_clean(name, symbol):
            continue

        liq_usd = float((p.get("liquidity") or {}).get("usd", 0))
        mc_usd = float(p.get("marketCap") or p.get("fdv") or 0)
        vol_obj = p.get("volume") or {}
        vol_5m = float(vol_obj.get("m5", 0))
        vol_1h = float(vol_obj.get("h1", 0))
        vol_24h = float(vol_obj.get("h24", 0))

        txns_1h = (p.get("txns") or {}).get("h1") or {}
        buys_1h = int(txns_1h.get("buys", 0))
        sells_1h = int(txns_1h.get("sells", 0))
        total_txns_1h = buys_1h + sells_1h
        buy_pct_1h = (buys_1h / total_txns_1h * 100.0) if total_txns_1h > 0 else 0.0

        chg_obj = p.get("priceChange") or {}
        chg_5m = float(chg_obj.get("m5", 0))
        chg_1h = float(chg_obj.get("h1", 0))
        price_usd = float(p.get("priceUsd", 0))

        created_ms = int(p.get("pairCreatedAt") or 0)
        age_hours = ((now_ms - created_ms) / 3_600_000.0) if created_ms > 0 else 24.0

        # شروط الفلترة الكمية لاكتشاف انفجار السيولة المبكر
        if price_usd <= 0 or liq_usd < MIN_LIQUIDITY_USD:
            continue
        if mc_usd <= 0 or mc_usd > MAX_MARKET_CAP_USD:
            continue
        if vol_5m < MIN_VOL_5M_USD or vol_1h < MIN_VOL_1H_USD:
            continue
        if total_txns_1h < 40 or buy_pct_1h < MIN_BUY_PRESSURE_PCT:
            continue
        if age_hours > MAX_TOKEN_AGE_HOURS:
            continue

        # الاحتفاظ بالزوج الأعلى سيولة لنفس العملة
        if mint not in best_by_token or liq_usd > best_by_token[mint]["liquidity_usd"]:
            best_by_token[mint] = {
                "mint": mint,
                "symbol": symbol,
                "name": name,
                "dex": str(p.get("dexId", "raydium")).upper(),
                "pair_url": str(p.get("url", f"https://dexscreener.com/solana/{mint}")),
                "price_usd": price_usd,
                "price_str": format_micro_price(price_usd),
                "liquidity_usd": liq_usd,
                "mc_usd": mc_usd,
                "vol_5m": vol_5m,
                "vol_1h": vol_1h,
                "vol_24h": vol_24h,
                "buys_1h": buys_1h,
                "sells_1h": sells_1h,
                "buy_pct_1h": buy_pct_1h,
                "chg_5m": chg_5m,
                "chg_1h": chg_1h,
                "age_hours": round(age_hours, 1),
            }

    candidates = sorted(
        best_by_token.values(),
        key=lambda x: (x["buy_pct_1h"], x["vol_5m"]),
        reverse=True,
    )

    verified_gems = []
    for gem in candidates[:8]:
        is_safe, safety_note, rug_score = check_rugcheck_safety(gem["mint"])
        if not is_safe:
            log.info(f"🛡️ استبعاد {gem['symbol']} ({gem['mint'][:6]}...): {safety_note}")
            continue
        gem["safety_note"] = safety_note
        gem["rug_score"] = rug_score
        gem["ai_read"] = analyze_with_gemini_quick(gem)
        verified_gems.append(gem)
        if len(verified_gems) >= 2:  # إرسال أقوى جوهرتين فقط في الدورة
            break

    if verified_gems:
        now_str = datetime.now(CAIRO_TZ).strftime("%Y-%m-%d %H:%M")
        msgs = [
            f"💎 <b>رادار محافظ وعملات Solana المستقل — ({len(verified_gems)}) جواهر عالية العائد</b>",
            f"💼 <b>خطة محفظة الـ 100$:</b> ادخل بـ <b>{SINGLE_BET_USD:.0f}$ فقط</b> لكل عملة (5 فرص منفصلة) | التوقيت: {now_str}\n",
        ]
        for idx, g in enumerate(verified_gems, 1):
            p = g["price_usd"]
            tp_2x = format_micro_price(p * 2.0)
            tp_5x = format_micro_price(p * 5.0)
            tp_10x = format_micro_price(p * 10.0)
            sl_p = format_micro_price(p * 0.65)  # وقف خسارة -35% لتقلبات سولانا

            msgs.append(
                f"<b>{idx}) 🔥 {html.escape(g['symbol'])} ({html.escape(g['name'])})</b> | منصة: <b>{g['dex']}</b>\n"
                f"• <b>عقد العملة (CA — اضغط للنسخ):</b>\n<code>{g['mint']}</code>\n"
                f"• <b>السعر الحالي:</b> <code>${g['price_str']}</code> (5د: <b>{g['chg_5m']:+.1f}%</b> | 1س: <b>{g['chg_1h']:+.1f}%</b>)\n"
                f"• <b>القيمة السوقية (MC):</b> <b>${g['mc_usd']:,.0f}</b> | <b>السيولة:</b> <b>${g['liquidity_usd']:,.0f}</b> | العمر: <b>{g['age_hours']} ساعة</b>\n"
                f"• <b>تدفق المحافظ الذكية (1س):</b> شراء <b>{g['buy_pct_1h']:.0f}%</b> ({g['buys_1h']} شراء / {g['sells_1h']} بيع) | سيولة 5د: <b>${g['vol_5m']:,.0f}</b>\n"
                f"• <b>درع الأمان (RugCheck):</b> 🛡️ {html.escape(g['safety_note'])}\n"
                f"• <b>قراءة الرادار:</b> {html.escape(g['ai_read'])}\n"
                f"🎯 <b>خطة المضاعفات (للدخول بـ 20$):</b>\n"
                f"   1️⃣ <b>سحب رأس المال (2x):</b> بيع 50% عند <code>${tp_2x}</code> (تسترد الـ 20$ كاملة وتكمل مجاناً)\n"
                f"   2️⃣ <b>الهدف المتوسط (5x):</b> بيع 25% عند <code>${tp_5x}</code>\n"
                f"   3️⃣ <b>ركوب القمة (10x - 100x 🚀):</b> اترك الـ 25% المتبقية من <code>${tp_10x}</code> فصاعداً\n"
                f"   🛑 <b>وقف الخسارة:</b> <code>${sl_p}</code> (-35%)\n"
                f"🔗 <a href=\"{g['pair_url']}\">الشارت الحي على DexScreener</a> | "
                f"<a href=\"https://rugcheck.xyz/tokens/{g['mint']}\">تقرير RugCheck</a>\n"
            )
            alerted[g["mint"]] = now_ts

        send_telegram("\n".join(msgs))
        log.info(f"✅ تم إرسال {len(verified_gems)} فرص Solana عالية العائد.")
    else:
        log.info("لا توجد عملات على Solana اجتازت فلتر المحافظ + أمان RugCheck في هذه الدورة.")

    save_sol_state(state)


if __name__ == "__main__":
    main()
