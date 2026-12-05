import os
import json
import time
import requests
from datetime import datetime, timezone, timedelta

# ==========================================
# إعدادات المفاتيح والخطة المالية
# ==========================================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

PORTFOLIO_TOTAL = 100
ENTRY_AMOUNT = 20
HISTORY_FILE = "sent_tokens.json"
COOLDOWN_SECONDS = 7200  # منع التكرار لمدة ساعتين (7200 ثانية)

# ==========================================
# إدارة ذاكرة العملات المرسلة (Smart Cooldown)
# ==========================================
def load_history():
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def save_history(history):
    now = time.time()
    # تنظيف السجل من العملات التي مر عليها أكثر من 24 ساعة
    cleaned = {k: v for k, v in history.items() if now - v.get("timestamp", 0) < 86400}
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(cleaned, f, indent=2)

def should_notify(ca, current_price, history):
    if ca not in history:
        return True
    last_entry = history[ca]
    elapsed = time.time() - last_entry.get("timestamp", 0)
    last_price = last_entry.get("price", 0)
    # السماح بالتنبيه مرة أخرى فقط بعد ساعتين أو عند صعود السعر +50%
    if elapsed >= COOLDOWN_SECONDS:
        return True
    if last_price > 0 and current_price >= last_price * 1.50:
        return True
    return False

# ==========================================
# فحص أمان العقد عبر RugCheck
# ==========================================
def check_rugcheck(ca):
    try:
        url = f"https://api.rugcheck.xyz/v1/tokens/{ca}/report/summary"
        res = requests.get(url, timeout=10)
        if res.status_code == 200:
            data = res.json()
            score = data.get("score", 9999)
            risks = data.get("risks", [])
            high_risks = [r for r in risks if r.get("level") in ["danger", "error"]]
            if not high_risks and score <= 500:
                return True, "ممتاز (عقد نظيف وسيولة آمنة)"
            elif not high_risks and score <= 1500:
                return True, "جيد (مخاطر تقنية منخفضة)"
        return False, "غير آمن"
    except Exception:
        return False, "تعذر الفحص"

# ==========================================
# تحليل الذكاء الاصطناعي (Gemini)
# ==========================================
def get_ai_analysis(token_data):
    if not GEMINI_API_KEY:
        return "فرصة مطابقة لشروط السيولة والزخم الشرائي اللحظي مع أمان عقد مرتفع."
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
        prompt = (
            f"أنت محلل عملات رقمية خبير على شبكة Solana. اكتب تقييماً احترافياً من سطرين فقط باللغة العربية "
            f"لعملة {token_data['symbol']} بناءً على البيانات التالية: "
            f"القيمة السوقية {token_data['mc']:,.0f}$، السيولة {token_data['liq']:,.0f}$، "
            f"نسبة الشراء في آخر ساعة {token_data['buy_ratio_1h']}%، "
            f"نسبة الشراء في آخر 5 دقائق {token_data['buy_ratio_5m']}%، "
            f"تغير السعر آخر 5 دقائق {token_data['change_5m']}%، وآخر ساعة {token_data['change_1h']}%. "
            f"اذكر نقطة القوة وأي مخاطرة باختصار شديد بدون مقدمات."
        )
        payload = {"contents": [{"parts": [{"text": prompt}]}]}
        res = requests.post(url, json=payload, timeout=15)
        if res.status_code == 200:
            text = res.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
            return text.replace("\n", " ")
    except Exception:
        pass
    return "زخم شرائي لحظي قوي وسيولة متوازنة مع اجتياز فحص أمان العقد."

# ==========================================
# جلب وفلترة فرص Solana من DexScreener
# ==========================================
def scan_solana_gems():
    history = load_history()
    candidates = []
    seen_cas = set()

    # جلب أحدث العملات النشطة والمُعززة على Solana
    endpoints = [
        "https://api.dexscreener.com/token-boosts/latest/v1",
        "https://api.dexscreener.com/token-boosts/top/v1"
    ]

    token_addresses = []
    for ep in endpoints:
        try:
            r = requests.get(ep, timeout=12)
            if r.status_code == 200:
                for item in r.json():
                    if item.get("chainId") == "solana":
                        ca = item.get("tokenAddress")
                        if ca and ca not in seen_cas:
                            seen_cas.add(ca)
                            token_addresses.append(ca)
        except Exception:
            continue

    now_ms = time.time() * 1000

    # فحص بيانات الأزواج لكل عملة
    for i in range(0, len(token_addresses), 25):
        batch = ",".join(token_addresses[i:i+25])
        try:
            res = requests.get(f"https://api.dexscreener.com/latest/dex/tokens/{batch}", timeout=15)
            if res.status_code != 200:
                continue
            pairs = res.json().get("pairs") or []
        except Exception:
            continue

        # اختيار الزوج الأعلى سيولة لكل عملة
        best_pairs = {}
        for p in pairs:
            if p.get("chainId") != "solana":
                continue
            ca = p.get("baseToken", {}).get("address")
            liq = float((p.get("liquidity") or {}).get("usd", 0))
            if ca and liq > float((best_pairs.get(ca, {}).get("liquidity") or {}).get("usd", 0)):
                best_pairs[ca] = p

        for ca, pair in best_pairs.items():
            try:
                price = float(pair.get("priceUsd") or 0)
                if price <= 0 or not should_notify(ca, price, history):
                    continue

                liq = float((pair.get("liquidity") or {}).get("usd", 0))
                mc = float(pair.get("marketCap") or pair.get("fdv") or 0)
                created_at = pair.get("pairCreatedAt") or now_ms
                age_hours = max((now_ms - created_at) / (1000 * 3600), 0.1)

                # 1. فلتر السيولة والقيمة السوقية وعمر العملة
                if liq < 45000 or mc < 80000 or mc > 2500000:
                    continue
                if (liq / mc) < 0.12:  # السيولة لا تقل عن 12% من القيمة السوقية
                    continue
                if age_hours > 24:
                    continue

                # 2. فلتر منع النزيف والقمم الهابطة (Anti-Dump)
                price_change = pair.get("priceChange") or {}
                change_5m = float(price_change.get("m5") or 0)
                change_1h = float(price_change.get("h1") or 0)
                if change_5m < -3.0 or change_1h < -8.0:
                    continue

                # 3. فلتر تدفق السيولة وضغط الشراء اللحظي (5 دقائق و 1 ساعة)
                txns = pair.get("txns") or {}
                tx_5m = txns.get("m5") or {}
                tx_1h = txns.get("h1") or {}

                buys_5m = int(tx_5m.get("buys") or 0)
                sells_5m = int(tx_5m.get("sells") or 0)
                total_5m = buys_5m + sells_5m

                buys_1h = int(tx_1h.get("buys") or 0)
                sells_1h = int(tx_1h.get("sells") or 0)
                total_1h = buys_1h + sells_1h

                vol_5m = float((pair.get("volume") or {}).get("m5") or 0)

                if total_5m < 15 or total_1h < 80 or vol_5m < 5000:
                    continue

                buy_ratio_5m = round((buys_5m / total_5m) * 100)
                buy_ratio_1h = round((buys_1h / total_1h) * 100)

                if buy_ratio_5m < 60 or buy_ratio_1h < 62:
                    continue

                # 4. فحص درع الأمان RugCheck
                is_safe, safety_text = check_rugcheck(ca)
                if not is_safe:
                    continue

                base = pair.get("baseToken") or {}
                token_info = {
                    "ca": ca,
                    "name": base.get("name", "Unknown"),
                    "symbol": base.get("symbol", "TOKEN"),
                    "dex": pair.get("dexId", "RAYDIUM").upper(),
                    "price": price,
                    "mc": mc,
                    "liq": liq,
                    "age": round(age_hours, 1),
                    "change_5m": change_5m,
                    "change_1h": change_1h,
                    "buys_1h": buys_1h,
                    "sells_1h": sells_1h,
                    "buy_ratio_1h": buy_ratio_1h,
                    "buy_ratio_5m": buy_ratio_5m,
                    "vol_5m": vol_5m,
                    "safety": safety_text,
                    "score": (buy_ratio_5m * 1.5) + buy_ratio_1h + (vol_5m / 1000)
                }
                candidates.append(token_info)

            except Exception:
                continue

    # ترتيب الفرص حسب الأقوى زخماً واختيار أفضل 3 فرص كحد أقصى
    candidates.sort(key=lambda x: x["score"], reverse=True)
    top_gems = candidates[:3]

    if not top_gems:
        print("لا توجد فرص جديدة مطابقة للشروط الصارمة في هذه الدورة.")
        return

    # بناء رسالة تليجرام
    cairo_tz = timezone(timedelta(hours=2))
    now_str = datetime.now(cairo_tz).strftime("%d-%m-%Y %H:%M")

    msg_lines = [
        f"💎 <b>رادار محافظ وعملات Solana المطوّر (V2.0) – ({len(top_gems)}) جواهر عالية العائد</b>",
        f"💼 <b>خطة محفظة الـ {PORTFOLIO_TOTAL}$:</b> ادخل بـ <b>{ENTRY_AMOUNT}$</b> فقط لكل عملة (5 فرص منفصلة) | التوقيت: <code>{now_str}</code>\n"
    ]

    for idx, t in enumerate(top_gems, 1):
        ai_note = get_ai_analysis(t)
        p_2x = t["price"] * 2
        p_5x = t["price"] * 5
        p_10x = t["price"] * 10
        p_sl = t["price"] * 0.65

        dex_url = f"https://dexscreener.com/solana/{t['ca']}"
        rug_url = f"https://rugcheck.xyz/tokens/{t['ca']}"

        block = (
            f"<b>{idx}) 🔥 {t['symbol']} ({t['name']}) | منصة: {t['dex']}</b>\n"
            f"• <b>عقد العملة (CA – اضغط للنسخ):</b>\n<code>{t['ca']}</code>\n"
            f"• <b>السعر الحالي:</b> <code>{t['price']:.6f}$</code> (5د: <b>{t['change_5m']:+.1f}%</b> | 1س: <b>{t['change_1h']:+.1f}%</b>)\n"
            f"• <b>القيمة السوقية (MC):</b> {t['mc']:,.0f}$ | <b>السيولة:</b> {t['liq']:,.0f}$ | <b>العمر:</b> {t['age']} ساعة\n"
            f"• <b>تدفق المحافظ الذكية:</b> 1س شراء <b>{t['buy_ratio_1h']}%</b> ({t['buys_1h']} شراء / {t['sells_1h']} بيع) | 5د شراء <b>{t['buy_ratio_5m']}%</b> | سيولة 5د: <b>{t['vol_5m']:,.0f}$</b>\n"
            f"• <b>درع الأمان (RugCheck):</b> 🛡️ {t['safety']}\n"
            f"• <b>قراءة الرادار:</b> {ai_note}\n"
            f"🎯 <b>خطة المضاعفات (للدخول بـ {ENTRY_AMOUNT}$):</b>\n"
            f"  1️⃣ <b>سحب رأس المال (2x):</b> بيع 50% عند <code>{p_2x:.6f}$</code> (تسترد الـ {ENTRY_AMOUNT}$ كاملة وتكمل مجاناً)\n"
            f"  2️⃣ <b>الهدف المتوسط (5x):</b> بيع 25% عند <code>{p_5x:.6f}$</code>\n"
            f"  3️⃣ <b>ركوب القمة (10x - 100x 🚀):</b> اترك الـ 25% المتبقية من <code>{p_10x:.6f}$</code> فصاعداً\n"
            f"  🛑 <b>وقف الخسارة:</b> <code>{p_sl:.6f}$</code> (-35%)\n"
            f"🔗 <a href='{dex_url}'>الشارت الحي على DexScreener</a> | <a href='{rug_url}'>تقرير RugCheck</a>\n"
        )
        msg_lines.append(block)

        # تسجيل العملة في الذاكرة لمنع التكرار لمدة ساعتين
        history[t["ca"]] = {
            "symbol": t["symbol"],
            "price": t["price"],
            "timestamp": time.time()
        }

    send_telegram("\n".join(msg_lines))
    save_history(history)

def send_telegram(text):
    if not TELEGRAM_TOKEN or not CHAT_ID:
        print("بيانات تليجرام غير مكتملة.")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }
    requests.post(url, json=payload, timeout=15)

if __name__ == "__main__":
    scan_solana_gems()
