import os
import json
import time
import requests
from datetime import datetime, timezone, timedelta

# ==========================================
# إعدادات المفاتيح والخطة المالية (V4.0 - الإصدار الاحترافي المحصّن)
# ==========================================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
# يمكنك إضافة SOLANA_RPC_URL في GitHub Secrets من Helius مجاناً أو تركه على الافتراضي
SOLANA_RPC = os.getenv("SOLANA_RPC_URL") or "https://api.mainnet-beta.solana.com"

PORTFOLIO_TOTAL = 100
ENTRY_AMOUNT = 10      # 10 طلقات × 10$
MIN_LIQUIDITY = 11000  # الحد الأدنى للسيولة 11,000$
HISTORY_FILE = "sent_tokens.json"
WALLETS_FILE = "smart_wallets.json"
TRADES_FILE = "my_trades.json"
COOLDOWN_SECONDS = 7200

SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
IGNORED_MINTS = {SOL_MINT, USDC_MINT, USDT_MINT}

# ==========================================
# 1. أدوات المساعدة وتنسيق الأسعار الدقيقة
# ==========================================
def fmt_price(p):
    """تنسيق ديناميكي للأسعار يحفظ الأصفار العشرية الدقيقة لعملات الميم"""
    if p <= 0:
        return "0.00"
    if p >= 0.01:
        return f"{p:.4f}"
    elif p >= 0.0001:
        return f"{p:.6f}"
    return f"{p:.10f}".rstrip("0").rstrip(".")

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

def rpc_batch_transactions(signatures):
    """جلب تفاصيل عدة معاملات في طلب RPC واحد (Batch) لتجنب حظر 429"""
    if not signatures:
        return []
    batch_payload = [
        {
            "jsonrpc": "2.0",
            "id": i,
            "method": "getTransaction",
            "params": [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}]
        }
        for i, sig in enumerate(signatures)
    ]
    try:
        res = requests.post(SOLANA_RPC, json=batch_payload, timeout=15)
        if res.status_code == 200 and isinstance(res.json(), list):
            return [item.get("result") for item in res.json() if item.get("result")]
    except Exception:
        pass
    return []

# ==========================================
# 2. مراقب صفقاتك المفتوحة مع الإغلاق التلقائي
# ==========================================
def monitor_active_trades():
    trades = load_json(TRADES_FILE, [])
    if not trades:
        return

    updated_trades = []
    alerts = []

    for trade in trades:
        # تخطي الصفقات المغلقة لتوفير طلبات الشبكة
        if trade.get("status") == "closed":
            updated_trades.append(trade)
            continue

        ca = trade.get("ca", "").strip()
        entry_price = float(trade.get("entry_price") or 0)
        symbol = trade.get("symbol", "TOKEN")
        alerted = trade.get("alerted", [])

        if not ca or entry_price <= 0:
            updated_trades.append(trade)
            continue

        try:
            res = requests.get(f"https://api.dexscreener.com/latest/dex/tokens/{ca}", timeout=12)
            if res.status_code == 200:
                pairs = [p for p in (res.json().get("pairs") or []) if p.get("chainId") == "solana"]
                if pairs:
                    best_p = max(pairs, key=lambda x: float((x.get("liquidity") or {}).get("usd", 0)))
                    curr_price = float(best_p.get("priceUsd") or 0)
                    symbol = (best_p.get("baseToken") or {}).get("symbol", symbol)
                    trade["symbol"] = symbol

                    if curr_price > 0:
                        mult = curr_price / entry_price
                        pct = (mult - 1) * 100
                        dex_url = f"https://dexscreener.com/solana/{ca}"

                        if mult >= 20.0 and "20x" not in alerted:
                            alerts.append(
                                f"💎 <b>ضربة اليانصيب (20x) تحققت! — {symbol}</b>\n"
                                f"• دخولك: <code>{fmt_price(entry_price)}$</code> ⬅️ الآن: <code>{fmt_price(curr_price)}$</code> (<b>+{pct:,.0f}%</b>)\n"
                                f"• <b>القرار:</b> اجنِ أرباحك الآن واستمتع بالمضاعفات! 🚀 (تم إغلاق مراقبة الصفقة)\n"
                                f"🔗 <a href='{dex_url}'>افتح الشارت للبيع فوراً</a>"
                            )
                            alerted.append("20x")
                            trade["status"] = "closed"

                        elif mult >= 5.0 and "5x" not in alerted:
                            alerts.append(
                                f"🚀 <b>الهدف الثاني (5x) تحقق! — {symbol}</b>\n"
                                f"• دخولك: <code>{fmt_price(entry_price)}$</code> ⬅️ الآن: <code>{fmt_price(curr_price)}$</code> (<b>+{pct:,.0f}%</b>)\n"
                                f"• <b>القرار:</b> بع <b>25%</b> من الكمية الآن واترك الباقي لـ 20x!\n"
                                f"🔗 <a href='{dex_url}'>افتح الشارت للبيع</a>"
                            )
                            alerted.append("5x")

                        elif mult >= 2.0 and "2x" not in alerted:
                            alerts.append(
                                f"🎯 <b>مبروك! هدف تأمين رأس المال (2x) تحقق! — {symbol}</b>\n"
                                f"• دخولك: <code>{fmt_price(entry_price)}$</code> ⬅️ الآن: <code>{fmt_price(curr_price)}$</code> (<b>+{pct:,.0f}%</b>)\n"
                                f"• <b>القرار:</b> بع <b>50%</b> الآن لاسترداد رأس مالك (<b>{ENTRY_AMOUNT}$</b>) وأكمل مجاناً!\n"
                                f"🔗 <a href='{dex_url}'>افتح الشارت للبيع</a>"
                            )
                            alerted.append("2x")

                        elif mult <= 0.65 and "sl" not in alerted and "2x" not in alerted:
                            alerts.append(
                                f"🛑 <b>تنبيه وقف الخسارة (-35%) — {symbol}</b>\n"
                                f"• دخولك: <code>{fmt_price(entry_price)}$</code> ⬅️ الآن: <code>{fmt_price(curr_price)}$</code> (<b>{pct:.1f}%</b>)\n"
                                f"• <b>القرار:</b> العملة كسرت حد الأمان، اخرج لحماية باقي رأس المال. (تم إغلاق مراقبة الصفقة)\n"
                                f"🔗 <a href='{dex_url}'>افتح الشارت</a>"
                            )
                            alerted.append("sl")
                            trade["status"] = "closed"

                        trade["alerted"] = alerted
        except Exception:
            pass

        updated_trades.append(trade)

    save_json(TRADES_FILE, updated_trades)
    for alert_msg in alerts:
        send_telegram("🔔 <b>تنبيه عاجل من مراقب صفقاتك:</b>\n\n" + alert_msg)

# ==========================================
# 3. محرك المحافظ الرابحة (Batch RPC + تأكيد الشراء الفعلي)
# ==========================================
def discover_winning_wallets(top_pairs, wallets_db):
    """يستخرج المحافظ التي اشترت فعلياً (post_amt > pre_amt) في العملات الصاعدة"""
    for pair in top_pairs[:6]:
        pair_addr = pair.get("pairAddress")
        target_ca = (pair.get("baseToken") or {}).get("address")
        if not pair_addr or not target_ca:
            continue
        try:
            payload = {
                "jsonrpc": "2.0", "id": 1,
                "method": "getSignaturesForAddress",
                "params": [pair_addr, {"limit": 10}]
            }
            res = requests.post(SOLANA_RPC, json=payload, timeout=10).json()
            sigs = [s["signature"] for s in (res.get("result") or []) if not s.get("err")][:6]

            tx_results = rpc_batch_transactions(sigs)
            for result in tx_results:
                keys = result.get("transaction", {}).get("message", {}).get("accountKeys", [])
                signer = None
                for k in keys:
                    if isinstance(k, dict) and k.get("signer"):
                        signer = k.get("pubkey")
                        break
                    elif isinstance(k, str):
                        signer = k
                        break
                if not signer or len(signer) < 32:
                    continue

                meta = result.get("meta") or {}
                pre_tb = meta.get("preTokenBalances") or []
                post_tb = meta.get("postTokenBalances") or []

                pre_amt = 0.0
                for tb in pre_tb:
                    if tb.get("owner") == signer and tb.get("mint") == target_ca:
                        pre_amt = float((tb.get("uiTokenAmount") or {}).get("uiAmount") or 0)

                post_amt = 0.0
                for tb in post_tb:
                    if tb.get("owner") == signer and tb.get("mint") == target_ca:
                        post_amt = float((tb.get("uiTokenAmount") or {}).get("uiAmount") or 0)

                # تسجيل المحفظة فقط إذا زاد رصيدها (عملية شراء مؤكدة وليست بيع)
                if post_amt > pre_amt:
                    if signer not in wallets_db:
                        wallets_db[signer] = {
                            "wins": 1,
                            "last_seen": time.time(),
                            "sample_token": pair.get("baseToken", {}).get("symbol", "GEM")
                        }
                    else:
                        wallets_db[signer]["wins"] = wallets_db[signer].get("wins", 1) + 1
                        wallets_db[signer]["last_seen"] = time.time()
            time.sleep(0.3)
        except Exception:
            continue

    sorted_w = sorted(wallets_db.items(), key=lambda x: (x[1].get("wins", 0), x[1].get("last_seen", 0)), reverse=True)
    return dict(sorted_w[:40])

def scan_smart_wallets_buys(wallets_db):
    smart_buys = {}
    active_wallets = list(wallets_db.keys())[:15]

    for wallet in active_wallets:
        try:
            payload = {
                "jsonrpc": "2.0", "id": 1,
                "method": "getSignaturesForAddress",
                "params": [wallet, {"limit": 4}]
            }
            res = requests.post(SOLANA_RPC, json=payload, timeout=8).json()
            sigs = [s["signature"] for s in (res.get("result") or [])
                    if not s.get("err") and (time.time() - (s.get("blockTime") or 0) <= 3600)][:3]

            tx_results = rpc_batch_transactions(sigs)
            for result in tx_results:
                meta = result.get("meta") or {}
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
            time.sleep(0.25)
        except Exception:
            continue

    return {k: list(v) for k, v in smart_buys.items()}

# ==========================================
# 4. فحص أمان العقد والمطلعين وقفل السيولة
# ==========================================
def check_rugcheck_strict(ca, require_full_lock=False):
    try:
        url = f"https://api.rugcheck.xyz/v1/tokens/{ca}/report"
        res = requests.get(url, timeout=12)
        if res.status_code == 200:
            data = res.json()
            score = data.get("score", 9999)
            risks = data.get("risks") or []
            high_risks = [r for r in risks if r.get("level") in ["danger", "error", "warn"]]

            insiders = data.get("insiderNetworks") or []
            if len(insiders) > 0:
                return False, f"مرفوض (رصد {len(insiders)} شبكات Insiders)"

            markets = data.get("markets") or []
            lp_locked_pct = 0
            for m in markets:
                lp = m.get("lp") or {}
                pct = float(lp.get("lpLockedPct") or 0)
                if pct > lp_locked_pct:
                    lp_locked_pct = pct

            if require_full_lock and lp_locked_pct < 95:
                return False, f"مرفوض (السيولة غير مقفولة بالكامل: {lp_locked_pct:.0f}%)"

            if not high_risks and score <= 600:
                lock_txt = f"سيولة مقفولة {lp_locked_pct:.0f}%" if lp_locked_pct > 0 else "عقد نظيف"
                return True, f"ممتاز ({lock_txt} | 0 Insiders)"
            elif len([r for r in risks if r.get("level") in ["danger", "error"]]) == 0 and score <= 1000:
                return True, "جيد (مخاطر منخفضة | 0 Insiders)"
        return False, "غير آمن"
    except Exception:
        return False, "تعذر الفحص"

def get_ai_analysis(t):
    if not GEMINI_API_KEY:
        return "عملة جديدة نظيفة خالية من شبكات المطلعين ذات زخم شرائي مبكر."
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
        status_note = "مولود جديد في أول دقائق الإنشاء!" if t["is_newborn"] else "زخم شراء مبكر."
        prompt = (
            f"أنت خبير عملات ميم مبكرة على Solana. اكتب تقييماً حاسماً من سطرين بالعربية لعملة {t['symbol']}: "
            f"{status_note} ماركت كاب {t['mc']:,.0f}$، سيولة {t['liq']:,.0f}$، عمر {t['age_mins']} دقيقة، "
            f"شراء آخر 5 دقائق {t['buy_ratio_5m']}%، تغير 5د {t['change_5m']}%. "
            f"اذكر فرصة المضاعفات والمخاطرة باختصار شديد بدون مقدمات."
        )
        res = requests.post(url, json={"contents": [{"parts": [{"text": prompt}]}]}, timeout=15)
        if res.status_code == 200:
            return res.json()["candidates"][0]["content"]["parts"][0]["text"].strip().replace("\n", " ")
    except Exception:
        pass
    return "رصد مبكر في منطقة الماركت كاب الصغير مع تفوق المشترين وخلو تام من المطلعين."

# ==========================================
# 5. المحرك الشامل
# ==========================================
def run_hybrid_radar():
    monitor_active_trades()

    history = load_json(HISTORY_FILE, {})
    wallets_db = load_json(WALLETS_FILE, {})

    smart_wallet_hits = scan_smart_wallets_buys(wallets_db)
    candidate_cas = set(smart_wallet_hits.keys())

    for ep in [
        "https://api.dexscreener.com/token-profiles/latest/v1",
        "https://api.dexscreener.com/token-boosts/latest/v1",
        "https://api.dexscreener.com/token-boosts/top/v1"
    ]:
        try:
            r = requests.get(ep, timeout=12)
            if r.status_code == 200:
                for item in r.json():
                    if item.get("chainId") == "solana" and item.get("tokenAddress"):
                        candidate_cas.add(item["tokenAddress"])
        except Exception:
            continue

    for query in ["pumpswap", "pump", "raydium", "sol"]:
        try:
            r = requests.get(f"https://api.dexscreener.com/latest/dex/search?q={query}", timeout=12)
            if r.status_code == 200:
                for p in (r.json().get("pairs") or []):
                    if p.get("chainId") == "solana":
                        ca = (p.get("baseToken") or {}).get("address")
                        if ca:
                            candidate_cas.add(ca)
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
                age_mins = max(round((now_ms - created_at) / (1000 * 60), 1), 1.0)
                age_hours = round(age_mins / 60.0, 2)

                price_change = pair.get("priceChange") or {}
                change_5m = float(price_change.get("m5") or 0)
                change_1h = float(price_change.get("h1") or 0)

                if change_1h >= 35 and liq >= MIN_LIQUIDITY and age_hours <= 12:
                    all_valid_pairs.append(pair)

                if price <= 0 or not should_notify(ca, price, history):
                    continue

                matched_wallets = smart_wallet_hits.get(ca, [])
                is_wallet_pick = len(matched_wallets) > 0
                is_newborn = age_mins <= 45

                max_mc = 350000 if is_wallet_pick else 220000
                if liq < MIN_LIQUIDITY or mc < 35000 or mc > max_mc:
                    continue
                if age_hours > 4.0:
                    continue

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

                if is_newborn:
                    if total_5m < 8 or vol_5m < 2000:
                        continue
                    buy_ratio_5m = round((buys_5m / total_5m) * 100)
                    buy_ratio_1h = round((buys_1h / max(total_1h, 1)) * 100)
                    if buy_ratio_5m < 58:
                        continue
                else:
                    if total_5m < 10 or total_1h < 40 or vol_5m < 3000:
                        continue
                    buy_ratio_5m = round((buys_5m / total_5m) * 100)
                    buy_ratio_1h = round((buys_1h / total_1h) * 100)
                    if buy_ratio_5m < 60 or buy_ratio_1h < 58:
                        continue

                is_safe, safety_text = check_rugcheck_strict(ca, require_full_lock=is_newborn)
                if not is_safe:
                    continue

                base = pair.get("baseToken") or {}
                newborn_bonus = 120 if is_newborn else 0
                score = newborn_bonus + (len(matched_wallets) * 150) + (buy_ratio_5m * 1.5) + (vol_5m / 800)

                final_gems.append({
                    "ca": ca,
                    "name": base.get("name", "Unknown"),
                    "symbol": base.get("symbol", "GEM"),
                    "dex": pair.get("dexId", "PUMPSWAP").upper(),
                    "price": price,
                    "mc": mc,
                    "liq": liq,
                    "age_mins": age_mins,
                    "age": age_hours,
                    "is_newborn": is_newborn,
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

    updated_wallets = discover_winning_wallets(all_valid_pairs, wallets_db)
    save_json(WALLETS_FILE, updated_wallets)

    final_gems.sort(key=lambda x: x["score"], reverse=True)
    top_gems = final_gems[:3]

    if not top_gems:
        print(f"تم فحص {len(ca_list)} عملة وتحديث {len(updated_wallets)} محفظة رابحة. لا توجد عملات جديدة نظيفة مطابقة حالياً.")
        return

    cairo_tz = timezone(timedelta(hours=2))
    now_str = datetime.now(cairo_tz).strftime("%d-%m-%Y %H:%M")

    # إرسال ترويسة التقرير أولاً ثم كل جوهرة في رسالة مستقلة لتجنب حد 4096 حرفاً
    header = (
        f"🎰 <b>رادار المواليد الجدد والمحافظ الرابحة (V4.0) — ({len(top_gems)}) جواهر نظيفة</b>\n"
        f"💼 <b>خطة محفظة الـ {PORTFOLIO_TOTAL}$:</b> ادخل بـ <b>{ENTRY_AMOUNT}$</b> فقط لكل عملة | المحافظ الرابحة: <b>{len(updated_wallets)} محفظة</b> | <code>{now_str}</code>"
    )
    send_telegram(header)

    for idx, t in enumerate(top_gems, 1):
        ai_note = get_ai_analysis(t)
        p_2x = t["price"] * 2
        p_5x = t["price"] * 5
        p_20x = t["price"] * 20
        p_sl = t["price"] * 0.65

        dex_url = f"https://dexscreener.com/solana/{t['ca']}"
        rug_url = f"https://rugcheck.xyz/tokens/{t['ca']}"

        if t["is_newborn"]:
            source_tag = f"🍼 <b>مولود جديد نظيف (عمره {t['age_mins']:.0f} دقيقة فقط!):</b> تم رصده لحظة الإنشاء"
        elif t["smart_wallets"]:
            w_sample = t["smart_wallets"][0]
            gmgn_url = f"https://gmgn.ai/sol/address/{w_sample}"
            source_tag = f"🐋 <b>إشارة محفظة رابحة ({len(t['smart_wallets'])}):</b> <a href='{gmgn_url}'>{w_sample[:6]}...{w_sample[-4:]}</a>"
        else:
            source_tag = "🚀 <b>رصد مبكر:</b> انفجار زخم شراء في منطقة الماركت كاب الصغير"

        age_display = f"{t['age_mins']:.0f} دقيقة" if t["age_mins"] < 60 else f"{t['age']} ساعة"

        block = (
            f"<b>{idx}) 🔥 {t['symbol']} ({t['name']}) | منصة: {t['dex']}</b>\n"
            f"• {source_tag}\n"
            f"• <b>عقد العملة (CA – اضغط للنسخ):</b>\n<code>{t['ca']}</code>\n"
            f"• <b>سعر الدخول المقترح:</b> <code>{fmt_price(t['price'])}$</code> (5د: <b>{t['change_5m']:+.1f}%</b> | 1س: <b>{t['change_1h']:+.1f}%</b>)\n"
            f"• <b>الماركت كاب (MC):</b> <b>{t['mc']:,.0f}$</b> | <b>السيولة:</b> {t['liq']:,.0f}$ | <b>العمر:</b> {age_display}\n"
            f"• <b>تدفق السيولة:</b> 5د شراء <b>{t['buy_ratio_5m']}%</b> ({t['vol_5m']:,.0f}$) | 1س شراء <b>{t['buy_ratio_1h']}%</b> ({t['buys_1h']} شراء / {t['sells_1h']} بيع)\n"
            f"• <b>درع الأمان (RugCheck):</b> 🛡️ {t['safety']}\n"
            f"• <b>قراءة الرادار:</b> {ai_note}\n"
            f"🎯 <b>خطة اليانصيب (للدخول بـ {ENTRY_AMOUNT}$):</b>\n"
            f"  1️⃣ <b>تأمين رأس المال (2x):</b> بيع 50% عند <code>{fmt_price(p_2x)}$</code> (تسترد الـ {ENTRY_AMOUNT}$ وتكمل مجاناً)\n"
            f"  2️⃣ <b>جني ربح أول (5x):</b> بيع 25% عند <code>{fmt_price(p_5x)}$</code>\n"
            f"  3️⃣ <b>ضربة اليانصيب (20x - 50x 🚀):</b> اترك الـ 25% المتبقية من <code>{fmt_price(p_20x)}$</code> فصاعداً\n"
            f"  🛑 <b>وقف الخسارة:</b> <code>{fmt_price(p_sl)}$</code> (-35%)\n"
            f"🔗 <a href='{dex_url}'>الشارت الحي على DexScreener</a> | <a href='{rug_url}'>تقرير RugCheck</a>"
        )
        send_telegram(block)
        time.sleep(0.5)

        history[t["ca"]] = {
            "symbol": t["symbol"],
            "price": t["price"],
            "timestamp": time.time()
        }

    now_ts = time.time()
    cleaned_hist = {k: v for k, v in history.items() if now_ts - v.get("timestamp", 0) < 86400}
    save_json(HISTORY_FILE, cleaned_hist)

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
