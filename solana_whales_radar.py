import os
import json
import time
import requests
from datetime import datetime, timezone, timedelta

# ==========================================
# إعدادات المفاتيح والخطة المالية (V5.1 - إصلاح SyntaxError + فلاتر متوازنة + دعم PumpSwap)
# ==========================================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
SOLANA_RPC = os.getenv("SOLANA_RPC_URL") or "https://api.mainnet-beta.solana.com"

PORTFOLIO_TOTAL = 100
ENTRY_AMOUNT = 10          # 10 طلقات × 10$
MIN_LIQUIDITY = 5000       # الحد الأدنى للسيولة 5,000$
FEE_PCT = 2.0              # خصم تقديري 2% لرسوم Solana + المنصة (Slippage & Gas)
HISTORY_FILE = "sent_tokens.json"
WALLETS_FILE = "smart_wallets.json"
TRADES_FILE = "my_trades.json"
STATS_FILE = "stats.json"
COOLDOWN_SECONDS = 21600   # منع تكرار إرسال نفس العملة لمدة 6 ساعات

SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
IGNORED_MINTS = {SOL_MINT, USDC_MINT, USDT_MINT}

# ==========================================
# 1. أدوات المساعدة وتنسيق الأسعار
# ==========================================
def fmt_price(p):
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
    elapsed = time.time() - history[ca].get("timestamp", 0)
    return elapsed >= COOLDOWN_SECONDS

def send_telegram(text):
    if not TELEGRAM_TOKEN or not CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    try:
        requests.post(url, json={
            "chat_id": CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True
        }, timeout=15)
    except Exception:
        pass

# ==========================================
# 2. نظام الإحصائيات الدائم والرد على أمر /stats
# ==========================================
def init_stats():
    return {
        "last_update_id": 0,
        "closed_trades": []
    }

def record_closed_trade(symbol, dex, strategy, entry_price, exit_price, peak_price):
    stats = load_json(STATS_FILE, init_stats())
    raw_pct = ((exit_price - entry_price) / entry_price) * 100
    net_pct = round(raw_pct - FEE_PCT, 2)
    peak_pct = round(((peak_price - entry_price) / entry_price) * 100, 1)

    if net_pct > 5.0:
        outcome = "win"
    elif net_pct >= -2.0:
        outcome = "breakeven"
    else:
        outcome = "loss"

    stats["closed_trades"].append({
        "symbol": symbol,
        "dex": dex,
        "strategy": strategy,
        "entry": entry_price,
        "exit": exit_price,
        "peak_pct": peak_pct,
        "net_pct": net_pct,
        "outcome": outcome,
        "closed_at": datetime.now(timezone(timedelta(hours=2))).strftime("%Y-%m-%d %H:%M")
    })
    save_json(STATS_FILE, stats)

def build_stats_report():
    stats = load_json(STATS_FILE, init_stats())
    trades = stats.get("closed_trades", [])

    if not trades:
        return (
            "📊 <b>التقرير الإحصائي الدائم بعد خصم العمولات — Solana Sniper V5.1</b>\n\n"
            "• لا توجد صفقات مغلقة مسجلة بعد.\n"
            "• أضف صفقاتك في <code>my_trades.json</code> وسيتم حساب الأرباح الصافية ونسبة النجاح تلقائياً عند الإغلاق!"
        )

    total = len(trades)
    wins = [t for t in trades if t["outcome"] == "win"]
    losses = [t for t in trades if t["outcome"] == "loss"]
    breakevens = [t for t in trades if t["outcome"] == "breakeven"]

    win_rate = round((len(wins) / total) * 100, 1)
    total_net_pct = round(sum(t["net_pct"] for t in trades), 2)
    avg_win = round(sum(t["net_pct"] for t in wins) / len(wins), 2) if wins else 0.0
    avg_loss = round(sum(t["net_pct"] for t in losses) / len(losses), 2) if losses else 0.0

    dex_map = {}
    for t in trades:
        d = t.get("dex", "PUMPSWAP")
        dex_map.setdefault(d, []).append(t)

    dex_lines = []
    for d, d_trades in dex_map.items():
        dw = len([x for x in d_trades if x["outcome"] == "win"])
        dl = len([x for x in d_trades if x["outcome"] == "loss"])
        d_rate = round((dw / len(d_trades)) * 100)
        d_net = round(sum(x["net_pct"] for x in d_trades), 2)
        dex_lines.append(f"• {d}: {dw} ربح / {dl} خسارة ({d_rate}%) | صافي: <b>{d_net:+.2f}%</b>")

    strat_map = {}
    for t in trades:
        s = t.get("strategy", "NEWBORN_GEM")
        strat_map.setdefault(s, []).append(t)

    strat_lines = []
    for s, s_trades in strat_map.items():
        sw = len([x for x in s_trades if x["outcome"] == "win"])
        sl = len([x for x in s_trades if x["outcome"] == "loss"])
        s_rate = round((sw / len(s_trades)) * 100)
        s_net = round(sum(x["net_pct"] for x in s_trades), 2)
        strat_lines.append(f"• {s}: {sw}W/{sl}L ({s_rate}%) | <b>{s_net:+.2f}%</b>")

    report = (
        f"📊 <b>التقرير الإحصائي الدائم بعد خصم العمولات — Solana Sniper V5.1</b>\n\n"
        f"• إجمالي الصفقات المغلقة: <b>{total}</b> (ربح: <b>{len(wins)}</b> ✅ | خسارة: <b>{len(losses)}</b> 🔴 | تعادل مؤمّن: <b>{len(breakevens)}</b> 🔒)\n"
        f"• نسبة النجاح الصافية: <b>{win_rate}%</b>\n"
        f"• صافي الربح التراكمي (بعد خصم {FEE_PCT}% رسوم): <b>{total_net_pct:+.2f}%</b>\n"
        f"• متوسط الصفقة الرابحة: <b>{avg_win:+.2f}%</b> | الخاسرة: <b>{avg_loss:+.2f}%</b>\n\n"
        f"🏛️ <b>الأداء حسب المنصة:</b>\n" + "\n".join(dex_lines) + "\n\n"
        f"🎯 <b>أبرز الاستراتيجيات:</b>\n" + "\n".join(strat_lines)
    )
    return report

def check_telegram_commands():
    """يفحص رسائل تليجرام الواردة ويرد فوراً على أمر /stats"""
    if not TELEGRAM_TOKEN or not CHAT_ID:
        return
    stats = load_json(STATS_FILE, init_stats())
    last_id = stats.get("last_update_id", 0)

    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
        res = requests.get(url, params={"offset": last_id + 1, "timeout": 5}, timeout=10)
        if res.status_code == 200:
            updates = res.json().get("result") or []
            max_id = last_id
            send_report = False

            for u in updates:
                uid = u.get("update_id", 0)
                if uid > max_id:
                    max_id = uid
                msg = u.get("message") or {}
                chat_id_str = str((msg.get("chat") or {}).get("id", ""))
                text = (msg.get("text") or "").strip().lower()

                if chat_id_str == str(CHAT_ID) and text in ["/stats", "stats", "احصائيات", "تقرير"]:
                    send_report = True

            if max_id > last_id:
                stats["last_update_id"] = max_id
                save_json(STATS_FILE, stats)

            if send_report:
                send_telegram(build_stats_report())
    except Exception:
        pass

# ==========================================
# 3. مراقب الصفقات + قفل الأرباح الديناميكي المتحرك (Trailing Stop)
# ==========================================
def monitor_active_trades():
    trades = load_json(TRADES_FILE, [])
    if not trades:
        return

    updated_trades = []
    live_updates = []

    for trade in trades:
        if trade.get("status") == "closed":
            updated_trades.append(trade)
            continue

        ca = trade.get("ca", "").strip()
        entry_price = float(trade.get("entry_price") or 0)
        symbol = trade.get("symbol", "TOKEN")
        dex = trade.get("dex", "PUMPSWAP")
        strategy = trade.get("strategy", "NEWBORN_GEM")
        peak_price = float(trade.get("peak_price") or entry_price)
        trailing_stop = float(trade.get("trailing_stop") or (entry_price * 0.65))
        lock_level = int(trade.get("lock_level") or 0)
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
                    dex = best_p.get("dexId", dex).upper()
                    trade["symbol"] = symbol
                    trade["dex"] = dex

                    if curr_price > 0:
                        if curr_price > peak_price:
                            peak_price = curr_price
                            trade["peak_price"] = peak_price

                        curr_pct = ((curr_price - entry_price) / entry_price) * 100
                        peak_pct = ((peak_price - entry_price) / entry_price) * 100
                        dex_url = f"https://dexscreener.com/solana/{ca}"

                        new_stop = trailing_stop
                        new_level = lock_level
                        level_desc = ""

                        if peak_pct >= 400 and lock_level < 4:
                            new_stop = entry_price * 3.80
                            new_level = 4
                            level_desc = "قفل ربح +280% بعد صعود 5x"
                        elif peak_pct >= 150 and lock_level < 3:
                            new_stop = entry_price * 1.90
                            new_level = 3
                            level_desc = "قفل ربح +90% بعد صعود 2.5x"
                        elif peak_pct >= 80 and lock_level < 2:
                            new_stop = entry_price * 1.35
                            new_level = 2
                            level_desc = "قفل ربح +35% بعد صعود +80%"
                        elif peak_pct >= 40 and lock_level < 1:
                            new_stop = entry_price * 1.05
                            new_level = 1
                            level_desc = "تأمين التعادل (+5% فوق الدخول) لحماية رأس المال والرسوم بالكامل"

                        if new_level > lock_level:
                            trailing_stop = new_stop
                            lock_level = new_level
                            trade["trailing_stop"] = trailing_stop
                            trade["lock_level"] = lock_level
                            stop_pct = ((trailing_stop - entry_price) / entry_price) * 100

                            live_updates.append(
                                f"📈 <b>رفع قفل الأرباح الديناميكي — {symbol} ({dex})</b>\n"
                                f"• الحالي: <code>{fmt_price(curr_price)}</code> (<b>{curr_pct:+.2f}%</b>) | القمة: <code>{fmt_price(peak_price)}</code> (<b>+{peak_pct:.1f}%</b>)\n"
                                f"• 🔒 تم رفع الوقف المضمون إلى: <code>{fmt_price(trailing_stop)}</code> (<b>{stop_pct:+.2f}%</b>)\n"
                                f"• السبب: {level_desc}."
                            )

                        if curr_price >= entry_price * 2.0 and "2x" not in alerted:
                            live_updates.append(
                                f"🎯 <b>هدف تأمين رأس المال (2x) — {symbol}</b>\n"
                                f"• السعر وصل <code>{fmt_price(curr_price)}$</code> (<b>+{curr_pct:.0f}%</b>) — بع <b>50%</b> لاسترداد الـ <b>{ENTRY_AMOUNT}$</b> وأكمل مجاناً!"
                            )
                            alerted.append("2x")

                        if curr_price >= entry_price * 5.0 and "5x" not in alerted:
                            live_updates.append(
                                f"🚀 <b>الهدف الثاني (5x) — {symbol}</b>\n"
                                f"• السعر وصل <code>{fmt_price(curr_price)}$</code> (<b>+{curr_pct:.0f}%</b>) — بع <b>25%</b> واترك الباقي لقفل الأرباح!"
                            )
                            alerted.append("5x")

                        if curr_price <= trailing_stop:
                            net_after_fee = curr_pct - FEE_PCT
                            if lock_level >= 1:
                                live_updates.append(
                                    f"🏆 <b>إغلاق صفقة {symbol} ({dex}) (ربح مؤمّن بقفل الأرباح (أعلى قمة +{peak_pct:.1f}%))</b>\n"
                                    f"• الدخول: <code>{fmt_price(entry_price)}</code> ⬅️ الخروج: <code>{fmt_price(curr_price)}</code> | الصافي بعد الرسوم: <b>{net_after_fee:+.2f}%</b>\n"
                                    f"🔗 <a href='{dex_url}'>افتح الشارت لتنفيذ البيع الآن</a>"
                                )
                            else:
                                live_updates.append(
                                    f"🛑 <b>إغلاق صفقة {symbol} ({dex}) (ضرب وقف الخسارة -35%)</b>\n"
                                    f"• الدخول: <code>{fmt_price(entry_price)}</code> ⬅️ الخروج: <code>{fmt_price(curr_price)}</code> | الصافي بعد الرسوم: <b>{net_after_fee:+.2f}%</b>\n"
                                    f"🔗 <a href='{dex_url}'>افتح الشارت للخروج</a>"
                                )

                            record_closed_trade(symbol, dex, strategy, entry_price, curr_price, peak_price)
                            trade["status"] = "closed"

                        trade["alerted"] = alerted
        except Exception:
            pass

        updated_trades.append(trade)

    save_json(TRADES_FILE, updated_trades)

    if live_updates:
        header = f"📡 <b>تحديث الرادار الحي للصفقات المفتوحة ({len(live_updates)})</b>\n\n"
        send_telegram(header + "\n\n".join(live_updates))

# ==========================================
# 4. محرك المحافظ الرابحة (Batch RPC)
# ==========================================
def rpc_batch_transactions(signatures):
    if not signatures:
        return []
    batch_payload = [
        {
            "jsonrpc": "2.0", "id": i,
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

def discover_winning_wallets(top_pairs, wallets_db):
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

                pre_amt = sum(float((tb.get("uiTokenAmount") or {}).get("uiAmount") or 0)
                              for tb in pre_tb if tb.get("owner") == signer and tb.get("mint") == target_ca)
                post_amt = sum(float((tb.get("uiTokenAmount") or {}).get("uiAmount") or 0)
                               for tb in post_tb if tb.get("owner") == signer and tb.get("mint") == target_ca)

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
# 5. فحص أمان العقد المتوازن (حماية من Freeze/Mint/LP Unlocked)
# ==========================================
def check_rugcheck_strict(ca, require_full_lock=False):
    try:
        url = f"https://api.rugcheck.xyz/v1/tokens/{ca}/report"
        res = requests.get(url, timeout=12)
        if res.status_code == 404:
            if ca.endswith("pump"):
                return True, "عملة Pump.fun حديثة (قيد الفهرسة)"
            return False, "غير مفهرس"

        if res.status_code == 200:
            data = res.json()
            score = float(data.get("score") or 0)
            risks = data.get("risks") or []
            token_meta = data.get("token") or {}

            if token_meta.get("freezeAuthority") is not None:
                return False, "مرفوض (صلاحية Freeze مفعّلة)"
            if token_meta.get("mintAuthority") is not None:
                return False, "مرفوض (صلاحية Mint مفعّلة)"

            insiders = data.get("insiderNetworks") or []
            if len(insiders) >= 3:
                return False, f"مرفوض (رصد {len(insiders)} شبكات Insiders)"

            fatal_keywords = ["freeze", "mint", "honeypot", "transfer fee", "rug", "large amount of lp unlocked"]
            for r in risks:
                r_name = str(r.get("name") or "").lower()
                if any(k in r_name for k in fatal_keywords):
                    return False, f"مرفوض ({r.get('name')})"

            if score > 150:
                return False, f"مرفوض (درجة خطر عالية: {score:.0f})"

            return True, f"نظيف ومؤمّن (Score: {score:.0f} | Insiders: {len(insiders)})"
        return False, "غير آمن"
    except Exception:
        return False, "تعذر الفحص"

def get_ai_analysis(t):
    if not GEMINI_API_KEY:
        return "عملة جديدة نظيفة خالية من التجميد والطباعة ذات زخم شرائي مبكر."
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
    return "رصد مبكر في منطقة الماركت كاب الصغير مع تفوق المشترين وخلو تام من التجميد."

# ==========================================
# 6. المحرك الرئيسي
# ==========================================
def run_hybrid_radar():
    # 1) فحص أوامر تليجرام (/stats)
    check_telegram_commands()

    # 2) فحص الصفقات المفتوحة وتحديث قفل الأرباح الديناميكي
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

                if change_1h >= 25 and liq >= MIN_LIQUIDITY and age_hours <= 24:
                    all_valid_pairs.append(pair)

                if price <= 0 or not should_notify(ca, price, history):
                    continue

                matched_wallets = smart_wallet_hits.get(ca, [])
                is_wallet_pick = len(matched_wallets) > 0
                is_newborn = age_mins <= 60

                max_mc = 500000 if is_wallet_pick else 350000
                if liq < MIN_LIQUIDITY or mc < 15000 or mc > max_mc:
                    continue
                if age_hours > 12.0:
                    continue

                if change_5m < -10.0 or change_1h < -15.0:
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
                    if total_5m < 4 or vol_5m < 600:
                        continue
                    buy_ratio_5m = round((buys_5m / total_5m) * 100)
                    buy_ratio_1h = round((buys_1h / max(total_1h, 1)) * 100)
                    if buy_ratio_5m < 52:
                        continue
                else:
                    if total_5m < 5 or total_1h < 15 or vol_5m < 1000:
                        continue
                    buy_ratio_5m = round((buys_5m / total_5m) * 100)
                    buy_ratio_1h = round((buys_1h / total_1h) * 100)
                    if buy_ratio_5m < 52 or buy_ratio_1h < 50:
                        continue

                is_safe, safety_text = check_rugcheck_strict(ca, require_full_lock=False)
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

    header = (
        f"🎰 <b>رادار المواليد الجدد والمحافظ الرابحة (V5.1) — ({len(top_gems)}) جواهر نظيفة</b>\n"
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
            f"🎯 <b>خطة اليانصيب + قفل الأرباح الديناميكي (دخول بـ {ENTRY_AMOUNT}$):</b>\n"
            f"  1️⃣ <b>تأمين رأس المال (2x):</b> بيع 50% عند <code>{fmt_price(p_2x)}$</code>\n"
            f"  2️⃣ <b>جني ربح أول (5x):</b> بيع 25% عند <code>{fmt_price(p_5x)}$</code>\n"
            f"  3️⃣ <b>ضربة اليانصيب (20x+ 🚀):</b> محمية تلقائياً بقفل الأرباح المتحرك\n"
            f"  🛑 <b>وقف الخسارة المبدئي:</b> <code>{fmt_price(p_sl)}$</code> (-35%)\n"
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

if __name__ == "__main__":
    run_hybrid_radar()
