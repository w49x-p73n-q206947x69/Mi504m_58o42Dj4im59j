import os
import json
import time
import requests
from datetime import datetime, timezone, timedelta

# ==========================================
# إعدادات المفاتيح والخطة المالية (V3.0)
# ==========================================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

PORTFOLIO_TOTAL = 100
ENTRY_AMOUNT = 10  # تقسيم الـ 100$ لـ 10 طلقات × 10$ لصيد اليانصيب
HISTORY_FILE = "sent_tokens.json"
WALLETS_FILE = "smart_wallets.json"
COOLDOWN_SECONDS = 7200  # منع التكرار لمدة ساعتين

SOLANA_RPC = "https://api.mainnet-beta.solana.com"
SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
IGNORED_MINTS = {SOL_MINT, USDC_MINT, USDT_MINT}

# ==========================================
# 1. إدارة ذاكرة العملات والمحافظ الذكية
# ==========================================
def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default
    return default

def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

def should_notify(ca, current_price, history):
    if ca not in history:
        return True
    last = history[ca]
    elapsed = time.time() - last.get("timestamp", 0)
    last_price = last.get("price", 0)
    if elapsed >= COOLDOWN_SECONDS:
        return True
    if last_price > 0 and current_price >= last_price * 1.50:
        return True
    return False

# ==========================================
# 2. محرك اكتشاف ومراقبة المحافظ الرابحة (Smart Money)
# ==========================================
def discover_winning_wallets(top_pairs, wallets_db):
    """يكتشف المحافظ التي اشترت مبكراً في العملات الصاعدة ويحفظها في smart_wallets.json"""
    for pair in top_pairs[:8]:
        pair_addr = pair.get("pairAddress")
        if not pair_addr:
            continue
        try:
            payload = {
                "jsonrpc": "2.0", "id": 1,
                "method": "getSignaturesForAddress",
                "params": [pair_addr, {"limit": 15}]
            }
            res = requests.post(SOLANA_RPC, json=payload, timeout=10).json()
            sigs = [s["signature"] for s in (res.get("result") or []) if not s.get("err")]

            for sig in sigs[:5]:
                tx_payload = {
                    "jsonrpc": "2.0", "id": 1,
                    "method": "getTransaction",
                    "params": [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}]
                }
                tx_res = requests.post(SOLANA_RPC, json=tx_payload, timeout=10).json()
                result = tx_res.get("result")
                if not result:
                    continue

                keys = result.get("transaction", {}).get("message", {}).get("accountKeys", [])
                signer = None
                for k in keys:
                    if isinstance(k, dict) and k.get("signer"):
                        signer = k.get("pubkey")
                        break
                if not signer or len(signer) < 32:
                    continue

                # التحقق من أن المحفظة حققت شراءً فعلياً للتوكن
                post_tokens = result.get("meta", {}).get("postTokenBalances") or []
                bought_mint = None
                for tb in post_tokens:
                    if tb.get("owner") == signer and tb.get("mint") not in IGNORED_MINTS:
                        bought_mint = tb.get("mint")
                        break

                if bought_mint:
                    if signer not in wallets_db:
                        wallets_db[signer] = {
                            "wins": 1,
                            "last_seen": time.time(),
                            "sample_token": pair.get("baseToken", {}).get("symbol", "GEM")
                        }
                    else:
                        wallets_db[signer]["wins"] = wallets_db[signer].get("wins", 1) + 1
                        wallets_db[signer]["last_seen"] = time.time()
                time.sleep(0.15)
        except Exception:
            continue

    # الاحتفاظ بأفضل 40 محفظة نشطة ورابحة فقط
    sorted_w = sorted(wallets_db.items(), key=lambda x: (x[1].get("wins", 0), x[1].get("last_seen", 0)), reverse=True)
    return dict(sorted_w[:40])

def scan_smart_wallets_buys(wallets_db):
    """يفحص أحدث مشتريات المحافظ الرابحة المحفوظة في القائمة"""
    smart_buys = {}  # ca -> list of wallets
    active_wallets = list(wallets_db.keys())[:20]

    for wallet in active_wallets:
        try:
            payload = {
                "jsonrpc": "2.0", "id": 1,
                "method": "getSignaturesForAddress",
                "params": [wallet, {"limit": 5}]
            }
            res = requests.post(SOLANA_RPC, json=payload, timeout=8).json()
            sigs = res.get("result") or []

            for s in sigs[:3]:
                if s.get("err"):
                    continue
                # فحص المعاملات التي تمت خلال آخر 45 دقيقة فقط
                block_time = s.get("blockTime") or 0
                if time.time() - block_time > 2700:
                    continue

                tx_payload = {
                    "jsonrpc": "2.0", "id": 1,
                    "method": "getTransaction",
                    "params": [s["signature"], {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}]
                }
                tx_res = requests.post(SOLANA_RPC, json=tx_payload, timeout=8).json()
                meta = (tx_res.get("result") or {}).get("meta") or {}
                post_tb = meta.get("postTokenBalances") or []
                pre_tb = meta.get("preTokenBalances") or []

                pre_amounts = {tb.get("mint"): float((tb.get("uiTokenAmount") or {}).get("uiAmount") or 0)
                               for tb in pre_tb if tb.get("owner") == wallet}

                for tb in post_tb:
                    if tb.get("owner") == wallet and tb.get("mint") not in IGNORED_MINTS:
                        mint = tb.get("mint")
                        post_amt = float((tb.get("uiTokenAmount") or {}).get("uiAmount") or 0)
                        if post_amt > pre_amounts.get(mint, 0):
                            smart_buys.setdefault(mint, set()).add(wallet)
                time.sleep(0.12)
        except Exception:
            continue

    return {k: list(v) for k, v in smart_buys.items()}

# ==========================================
# 3. فحص أمان العقد (RugCheck) والذكاء الاصطناعي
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
            if not high_risks and score <= 600:
                return True, "ممتاز (عقد نظيف وسيولة آمنة)"
            elif not high_risks and score <= 1500:
                return True, "جيد (مخاطر تقنية منخفضة)"
        return False, "غير آمن"
    except Exception:
        return False, "تعذر الفحص"

def get_ai_analysis(t):
    if not GEMINI_API_KEY:
        return "عملة يانصيب مبكرة ذات زخم شرائي عالٍ وأمان عقد ممتاز."
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
        wallet_note = f"تم رصد شراء من {len(t['smart_wallets'])} محفظة رابحة." if t["smart_wallets"] else "زخم حيتان مبكر."
        prompt = (
            f"أنت خبير عملات ميم مبكرة على Solana. اكتب تقييماً حاسماً من سطرين بالعربية لعملة {t['symbol']}: "
            f"ماركت كاب {t['mc']:,.0f}$، سيولة {t['liq']:,.0f}$، عمر {t['age']} ساعة، "
            f"شراء آخر 5 دقائق {t['buy_ratio_5m']}%، تغير 5د {t['change_5m']}%، {wallet_note} "
            f"اذكر فرصة المضاعفات والمخاطرة باختصار شديد بدون مقدمات."
        )
        res = requests.post(url, json={"contents": [{"parts": [{"text": prompt}]}]}, timeout=15)
        if res.status_code == 200:
            return res.json()["candidates"][0]["content"]["parts"][0]["text"].strip().replace("\n", " ")
    except Exception:
        pass
    return "دخول مبكر في منطقة الماركت كاب الصغير مع تفوق واضح للمشترين."

# ==========================================
# 4. المحرك الهجين (المحافظ الرابحة + جواهر اليانصيب)
# ==========================================
def run_hybrid_radar():
    history = load_json(HISTORY_FILE, {})
    wallets_db = load_json(WALLETS_FILE, {})

    # أولاً: فحص مشتريات المحافظ الرابحة المسجلة مسبقاً
    smart_wallet_hits = scan_smart_wallets_buys(wallets_db)
    candidate_cas = set(smart_wallet_hits.keys())

    # ثانياً: جلب أحدث عملات البدايات من DexScreener
    for ep in [
        "https://api.dexscreener.com/token-boosts/latest/v1",
        "https://api.dexscreener.com/token-profiles/latest/v1"
    ]:
        try:
            r = requests.get(ep, timeout=12)
            if r.status_code == 200:
                for item in r.json():
                    if item.get("chainId") == "solana" and item.get("tokenAddress"):
                        candidate_cas.add(item["tokenAddress"])
        except Exception:
            continue

    ca_list = list(candidate_cas)
    now_ms = time.time() * 1000
    all_valid_pairs = []
    final_gems = []

    for i in range(0, len(ca_list), 25):
        batch = ",".join(ca_list[i:i+25])
        try:
            res = requests.get(f"https://api.dexscreener.com/latest/dex/tokens/{batch}", timeout=15)
            if res.status_code != 200:
                continue
            pairs = res.json().get("pairs") or []
        except Exception:
            continue

        best_pairs = {}
        for p in pairs:
            if p.get("chainId") != "solana":
                continue
            ca = (p.get("baseToken") or {}).get("address")
            liq = float((p.get("liquidity") or {}).get("usd", 0))
            if ca and liq > float((best_pairs.get(ca, {}).get("liquidity") or {}).get("usd", 0)):
                best_pairs[ca] = p

        for ca, pair in best_pairs.items():
            try:
                price = float(pair.get("priceUsd") or 0)
                liq = float((pair.get("liquidity") or {}).get("usd", 0))
                mc = float(pair.get("marketCap") or pair.get("fdv") or 0)
                created_at = pair.get("pairCreatedAt") or now_ms
                age_hours = max((now_ms - created_at) / (1000 * 3600), 0.05)

                price_change = pair.get("priceChange") or {}
                change_5m = float(price_change.get("m5") or 0)
                change_1h = float(price_change.get("h1") or 0)

                # جمع العملات الصاعدة بقوة لاستخراج المحافظ الرابحة منها لاحقاً
                if change_1h >= 80 and liq >= 25000:
                    all_valid_pairs.append(pair)

                if price <= 0 or not should_notify(ca, price, history):
                    continue

                matched_wallets = smart_wallet_hits.get(ca, [])
                is_wallet_pick = len(matched_wallets) > 0

                # شروط اليانصيب المبكر (ماركت كاب 45k إلى 200k + عمر أقل من 2.5 ساعة)
                # أو مرونة أوسع قليلاً إذا اشترتها محفظة رابحة (حتى 350k)
                max_mc = 350000 if is_wallet_pick else 200000
                if liq < 18000 or mc < 45000 or mc > max_mc:
                    continue
                if age_hours > 2.5:
                    continue

                # فلتر منع النزيف والقمم الهابطة
                if change_5m < -3.0 or change_1h < -5.0:
                    continue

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

                if total_5m < 12 or total_1h < 50 or vol_5m < 4000:
                    continue

                buy_ratio_5m = round((buys_5m / total_5m) * 100)
                buy_ratio_1h = round((buys_1h / total_1h) * 100)

                if buy_ratio_5m < 62 or buy_ratio_1h < 60:
                    continue

                is_safe, safety_text = check_rugcheck(ca)
                if not is_safe:
                    continue

                base = pair.get("baseToken") or {}
                score = (len(matched_wallets) * 150) + (buy_ratio_5m * 1.5) + buy_ratio_1h + (vol_5m / 800)

                final_gems.append({
                    "ca": ca,
                    "name": base.get("name", "Unknown"),
                    "symbol": base.get("symbol", "GEM"),
                    "dex": pair.get("dexId", "PUMPSWAP").upper(),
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
                    "smart_wallets": matched_wallets,
                    "score": score
                })
            except Exception:
                continue

    # تحديث قاعدة بيانات المحافظ الرابحة تلقائياً من العملات المنفجرة
    updated_wallets = discover_winning_wallets(all_valid_pairs, wallets_db)
    save_json(WALLETS_FILE, updated_wallets)

    final_gems.sort(key=lambda x: x["score"], reverse=True)
    top_gems = final_gems[:3]

    if not top_gems:
        print(f"تم فحص السوق وتحديث {len(updated_wallets)} محفظة رابحة. لا توجد فرص يانصيب مطابقة حالياً.")
        return

    cairo_tz = timezone(timedelta(hours=2))
    now_str = datetime.now(cairo_tz).strftime("%d-%m-%Y %H:%M")

    msg_lines = [
        f"🎰 <b>رادار اليانصيب والمحافظ الرابحة (V3.0) – ({len(top_gems)}) جواهر مبكرة</b>",
        f"💼 <b>خطة محفظة الـ {PORTFOLIO_TOTAL}$:</b> ادخل بـ <b>{ENTRY_AMOUNT}$</b> فقط لكل عملة (10 طلقات منفصلة) | قاعدة المحافظ الرابحة: <b>{len(updated_wallets)} محفظة</b> | <code>{now_str}</code>\n"
    ]

    for idx, t in enumerate(top_gems, 1):
        ai_note = get_ai_analysis(t)
        p_2x = t["price"] * 2
        p_5x = t["price"] * 5
        p_20x = t["price"] * 20
        p_sl = t["price"] * 0.65

        dex_url = f"https://dexscreener.com/solana/{t['ca']}"
        rug_url = f"https://rugcheck.xyz/tokens/{t['ca']}"

        if t["smart_wallets"]:
            w_sample = t["smart_wallets"][0]
            gmgn_url = f"https://gmgn.ai/sol/address/{w_sample}"
            source_tag = f"🐋 <b>إشارة محفظة رابحة ({len(t['smart_wallets'])}):</b> <a href='{gmgn_url}'>{w_sample[:6]}...{w_sample[-4:]}</a> (اضغط لفحص أرباحها)"
        else:
            source_tag = "🚀 <b>رصد مبكر:</b> انفجار زخم شراء في منطقة الماركت كاب الصغير"

        block = (
            f"<b>{idx}) 🔥 {t['symbol']} ({t['name']}) | منصة: {t['dex']}</b>\n"
            f"• {source_tag}\n"
            f"• <b>عقد العملة (CA – اضغط للنسخ):</b>\n<code>{t['ca']}</code>\n"
            f"• <b>السعر الحالي:</b> <code>{t['price']:.6f}$</code> (5د: <b>{t['change_5m']:+.1f}%</b> | 1س: <b>{t['change_1h']:+.1f}%</b>)\n"
            f"• <b>الماركت كاب (MC):</b> <b>{t['mc']:,.0f}$</b> | <b>السيولة:</b> {t['liq']:,.0f}$ | <b>العمر:</b> {t['age']} ساعة\n"
            f"• <b>تدفق السيولة:</b> 5د شراء <b>{t['buy_ratio_5m']}%</b> ({t['vol_5m']:,.0f}$) | 1س شراء <b>{t['buy_ratio_1h']}%</b> ({t['buys_1h']} شراء / {t['sells_1h']} بيع)\n"
            f"• <b>درع الأمان (RugCheck):</b> 🛡️ {t['safety']}\n"
            f"• <b>قراءة الرادار:</b> {ai_note}\n"
            f"🎯 <b>خطة اليانصيب (للدخول بـ {ENTRY_AMOUNT}$):</b>\n"
            f"  1️⃣ <b>تأمين رأس المال (2x):</b> بيع 50% عند <code>{p_2x:.6f}$</code> (تسترد الـ {ENTRY_AMOUNT}$ وتكمل مجاناً)\n"
            f"  2️⃣ <b>جني ربح أول (5x):</b> بيع 25% عند <code>{p_5x:.6f}$</code>\n"
            f"  3️⃣ <b>ضربة اليانصيب (20x - 50x 🚀):</b> اترك الـ 25% المتبقية من <code>{p_20x:.6f}$</code> فصاعداً\n"
            f"  🛑 <b>وقف الخسارة:</b> <code>{p_sl:.6f}$</code> (-35%)\n"
            f"🔗 <a href='{dex_url}'>الشارت الحي على DexScreener</a> | <a href='{rug_url}'>تقرير RugCheck</a>\n"
        )
        msg_lines.append(block)

        history[t["ca"]] = {
            "symbol": t["symbol"],
            "price": t["price"],
            "timestamp": time.time()
        }

    # تنظيف السجل القديم وحفظه
    now_ts = time.time()
    cleaned_hist = {k: v for k, v in history.items() if now_ts - v.get("timestamp", 0) < 86400}
    save_json(HISTORY_FILE, cleaned_hist)
    send_telegram("\n".join(msg_lines))

def send_telegram(text):
    if not TELEGRAM_TOKEN or not CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    requests.post(url, json={
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }, timeout=15)

if __name__ == "__main__":
    run_hybrid_radar()
