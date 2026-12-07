import os
import json
import time
import requests
from datetime import datetime, timezone, timedelta

# ==========================================
# إعدادات المفاتيح والخطة المالية (V5.4 - الفلترة الذكية + حماية الأرباح)
# ==========================================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
SOLANA_RPC = os.getenv("SOLANA_RPC_URL") or "https://api.mainnet-beta.solana.com"

PORTFOLIO_TOTAL = 100
ENTRY_AMOUNT = 10          # 10 طلقات × 10$
MIN_LIQUIDITY = 10000      # الحد الأدنى للسيولة 10,000$ (مع شرط نسبة 15% من MC)
FEE_PCT = 2.0              # خصم تقديري 2% لرسوم الشبكة والمنصة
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

def get_token_live_info(ca):
    """جلب السعر والاسم والمنصة الحالية لأي عملة من DexScreener"""
    try:
        res = requests.get(f"https://api.dexscreener.com/latest/dex/tokens/{ca}", timeout=12)
        if res.status_code == 200:
            pairs = [p for p in (res.json().get("pairs") or []) if p.get("chainId") == "solana"]
            if pairs:
                best_p = max(pairs, key=lambda x: float((x.get("liquidity") or {}).get("usd", 0)))
                price = float(best_p.get("priceUsd") or 0)
                symbol = (best_p.get("baseToken") or {}).get("symbol", "TOKEN")
                dex = best_p.get("dexId", "PUMPSWAP").upper()
                return price, symbol, dex
    except Exception:
        pass
    return 0.0, "TOKEN", "PUMPSWAP"

# ==========================================
# 2. نظام الإحصائيات الدائم + الصفقات التلقائية + أوامر تليجرام
# ==========================================
def init_stats():
    return {
        "last_update_id": 0,
        "closed_trades": []
    }

def auto_open_trade(ca, symbol, dex, entry_price, strategy):
    """يفتح صفقة تلقائية في my_trades.json لكل عملة يرسلها الرادار"""
    trades = load_json(TRADES_FILE, [])
    for t in trades:
        if t.get("ca") == ca and t.get("status") == "open":
            return
    trades.append({
        "ca": ca,
        "symbol": symbol,
        "dex": dex,
        "strategy": strategy,
        "entry_price": entry_price,
        "status": "open",
        "source": "auto_radar",
        "alerted": [],
        "opened_at": datetime.now(timezone(timedelta(hours=2))).strftime("%Y-%m-%d %H:%M")
    })
    save_json(TRADES_FILE, trades)

def record_closed_trade(symbol, dex, strategy, entry_price, exit_price, secured_2x=False, is_be=False):
    stats = load_json(STATS_FILE, init_stats())
    raw_pct = ((exit_price - entry_price) / entry_price) * 100

    if secured_2x and raw_pct < 0:
        net_pct = round(50.0 - FEE_PCT, 2)
    elif is_be:
        net_pct = round(max(raw_pct, 0.0) - FEE_PCT, 2)
    else:
        net_pct = round(raw_pct - FEE_PCT, 2)

    if net_pct > 5.0:
        outcome = "win"
    elif net_pct >= -3.0:
        outcome = "breakeven"
    else:
        outcome = "loss"

    stats["closed_trades"].append({
        "symbol": symbol,
        "dex": dex,
        "strategy": strategy,
        "entry": entry_price,
        "exit": exit_price,
        "net_pct": net_pct,
        "outcome": outcome,
        "closed_at": datetime.now(timezone(timedelta(hours=2))).strftime("%Y-%m-%d %H:%M")
    })
    save_json(STATS_FILE, stats)

def build_open_trades_report():
    trades = load_json(TRADES_FILE, [])
    open_trades = [t for t in trades if t.get("status") == "open"]

    if not open_trades:
        return "📭 <b>لا توجد صفقات مفتوحة حالياً.</b>\nسيتم فتح الصفقات تلقائياً مع أول جوهرة يرصدها الرادار، أو يمكنك إضافتها بأمر:\n<code>/buy عقد_العملة سعر_الدخول</code>"

    lines = [f"📡 <b>الصفقات المفتوحة قيد المراقبة ({len(open_trades)}):</b>\n"]
    for idx, t in enumerate(open_trades, 1):
        ca = t.get("ca", "")
        symbol = t.get("symbol", "TOKEN")
        entry = float(t.get("entry_price") or 0)
        curr, _, _ = get_token_live_info(ca)
        if curr > 0 and entry > 0:
            pct = ((curr - entry) / entry) * 100
            status_icon = "🟢" if pct >= 0 else "🔴"
            tags = " | ".join(t.get("alerted", []))
            tag_str = f" [حالة: {tags}]" if tags else ""
            lines.append(
                f"{idx}) {status_icon} <b>{symbol}</b>: دخول <code>{fmt_price(entry)}$</code> ⬅️ الآن <code>{fmt_price(curr)}$</code> (<b>{pct:+.1f}%</b>){tag_str}"
            )
        else:
            lines.append(f"{idx}) ⏳ <b>{symbol}</b>: دخول <code>{fmt_price(entry)}$</code>")

    lines.append("\n💡 لإغلاق أي صفقة يدوياً اكتب: <code>/sell رمز_العملة</code>")
    return "\n".join(lines)

def build_stats_report():
    stats = load_json(STATS_FILE, init_stats())
    closed = stats.get("closed_trades", [])
    trades = load_json(TRADES_FILE, [])
    open_count = len([t for t in trades if t.get("status") == "open"])

    if not closed:
        return (
            "📊 <b>التقرير الإحصائي الدائم بعد خصم العمولات — Solana Sniper V5.4</b>\n\n"
            f"• الصفقات المفتوحة قيد المراقبة حالياً: <b>{open_count}</b>\n"
            "• الصفقات المغلقة المسجلة: <b>0</b> (ستُضاف تلقائياً فور ضرب الأهداف أو وقف الخسارة).\n\n"
            "💡 أرسل <code>/trades</code> لمتابعة أداء الصفقات المفتوحة لحظياً."
        )

    total = len(closed)
    wins = [t for t in closed if t["outcome"] == "win"]
    losses = [t for t in closed if t["outcome"] == "loss"]
    breakevens = [t for t in closed if t["outcome"] == "breakeven"]

    win_rate = round((len(wins) / total) * 100, 1)
    total_net_pct = round(sum(t["net_pct"] for t in closed), 2)
    avg_win = round(sum(t["net_pct"] for t in wins) / len(wins), 2) if wins else 0.0
    avg_loss = round(sum(t["net_pct"] for t in losses) / len(losses), 2) if losses else 0.0

    dex_map = {}
    for t in closed:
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
    for t in closed:
        s = t.get("strategy", "EARLY_GEM")
        strat_map.setdefault(s, []).append(t)

    strat_lines = []
    for s, s_trades in strat_map.items():
        sw = len([x for x in s_trades if x["outcome"] == "win"])
        sl = len([x for x in s_trades if x["outcome"] == "loss"])
        s_rate = round((sw / len(s_trades)) * 100)
        s_net = round(sum(x["net_pct"] for x in s_trades), 2)
        strat_lines.append(f"• {s}: {sw}W/{sl}L ({s_rate}%) | <b>{s_net:+.2f}%</b>")

    return (
        f"📊 <b>التقرير الإحصائي الدائم بعد خصم العمولات — Solana Sniper V5.4</b>\n\n"
        f"• إجمالي الصفقات المغلقة: <b>{total}</b> (ربح: <b>{len(wins)}</b> ✅ | خسارة: <b>{len(losses)}</b> 🔴 | تعادل: <b>{len(breakevens)}</b> 🔒)\n"
        f"• صفقات مفتوحة حالياً: <b>{open_count}</b> ⏳\n"
        f"• نسبة النجاح الصافية: <b>{win_rate}%</b>\n"
        f"• صافي الربح التراكمي (بعد خصم {FEE_PCT}% رسوم): <b>{total_net_pct:+.2f}%</b>\n"
        f"• متوسط الصفقة الرابحة: <b>{avg_win:+.2f}%</b> | الخاسرة: <b>{avg_loss:+.2f}%</b>\n\n"
        f"🏛️ <b>الأداء حسب المنصة:</b>\n" + "\n".join(dex_lines) + "\n\n"
        f"🎯 <b>أبرز الاستراتيجيات:</b>\n" + "\n".join(strat_lines)
    )

def handle_buy_command(parts):
    if len(parts) < 2:
        send_telegram("⚠️ الصيغة الصحيحة:\n<code>/buy عقد_العملة سعر_الدخول</code>\n(أو اكتب عقد العملة فقط وسيسجلها بالسعر الحالي)")
        return
    ca = parts[1].strip()
    live_price, symbol, dex = get_token_live_info(ca)
    entry_price = float(parts[2]) if len(parts) >= 3 else live_price

    if entry_price <= 0:
        send_telegram("❌ تعذر جلب سعر العملة، تأكد من صحة عقد العملة (CA).")
        return

    trades = load_json(TRADES_FILE, [])
    updated = False
    for t in trades:
        if t.get("ca") == ca and t.get("status") == "open":
            t["entry_price"] = entry_price
            t["source"] = "manual_user"
            updated = True
            break
    if not updated:
        trades.append({
            "ca": ca,
            "symbol": symbol,
            "dex": dex,
            "strategy": "MANUAL_ENTRY",
            "entry_price": entry_price,
            "status": "open",
            "source": "manual_user",
            "alerted": [],
            "opened_at": datetime.now(timezone(timedelta(hours=2))).strftime("%Y-%m-%d %H:%M")
        })
    save_json(TRADES_FILE, trades)
    send_telegram(
        f"✅ <b>تم تسجيل صفقة {symbol} ({dex}) بنجاح!</b>\n"
        f"• سعر الدخول: <code>{fmt_price(entry_price)}$</code>\n"
        f"• تأمين (+40%): <code>{fmt_price(entry_price * 1.4)}$</code> | هدف 2x: <code>{fmt_price(entry_price * 2)}$</code> | وقف الخسارة (-20%): <code>{fmt_price(entry_price * 0.80)}$</code>"
    )

def handle_sell_command(parts):
    if len(parts) < 2:
        send_telegram("⚠️ اكتب رمز العملة أو عقدها للإغلاق، مثال:\n<code>/sell Blip</code>")
        return
    target = parts[1].strip().lower()
    trades = load_json(TRADES_FILE, [])
    closed_any = False

    for t in trades:
        if t.get("status") != "open":
            continue
        if t.get("ca", "").lower() == target or t.get("symbol", "").lower() == target:
            ca = t.get("ca", "")
            entry = float(t.get("entry_price") or 0)
            symbol = t.get("symbol", "TOKEN")
            dex = t.get("dex", "PUMPSWAP")
            strategy = t.get("strategy", "EARLY_GEM")
            curr, _, _ = get_token_live_info(ca)
            if curr <= 0:
                curr = entry
            pct = ((curr - entry) / entry) * 100 if entry > 0 else 0
            secured_2x = "2x" in t.get("alerted", [])
            record_closed_trade(symbol, dex, strategy, entry, curr, secured_2x=secured_2x)
            t["status"] = "closed"
            closed_any = True
            send_telegram(
                f"🏁 <b>تم إغلاق صفقة {symbol} يدوياً وتسجيلها في الإحصائيات!</b>\n"
                f"• الدخول: <code>{fmt_price(entry)}$</code> ⬅️ الخروج: <code>{fmt_price(curr)}$</code> (<b>{pct - FEE_PCT:+.2f}%</b> صافي بعد الرسوم)"
            )
            break

    if closed_any:
        save_json(TRADES_FILE, trades)
    else:
        send_telegram("❌ لم يتم العثور على صفقة مفتوحة بهذا الاسم أو العقد.")

def check_telegram_commands():
    if not TELEGRAM_TOKEN or not CHAT_ID:
        return
    stats = load_json(STATS_FILE, init_stats())
    last_id = stats.get("last_update_id", 0)

    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
        res = requests.get(url, params={"offset": last_id + 1, "timeout": 5}, timeout=10)
        if res.status_code == 200:
            updates = res.json().get("result") or []
            if not updates:
                return
            max_id = last_id

            for u in updates:
                uid = u.get("update_id", 0)
                if uid > max_id:
                    max_id = uid
                msg = u.get("message") or {}
                chat_id_str = str((msg.get("chat") or {}).get("id", ""))
                raw_text = (msg.get("text") or "").strip()

                if chat_id_str != str(CHAT_ID) or not raw_text:
                    continue

                parts = raw_text.split()
                cmd = parts[0].lower()

                if cmd in ["/stats", "stats", "احصائيات", "تقرير"]:
                    send_telegram(build_stats_report())
                elif cmd in ["/trades", "trades", "صفقاتي", "الصفقات"]:
                    send_telegram(build_open_trades_report())
                elif cmd in ["/buy", "buy", "شراء"]:
                    handle_buy_command(parts)
                elif cmd in ["/sell", "sell", "بيع"]:
                    handle_sell_command(parts)

            if max_id > last_id:
                requests.get(url, params={"offset": max_id + 1, "timeout": 1}, timeout=5)
                stats["last_update_id"] = max_id
                save_json(STATS_FILE, stats)
    except Exception:
        pass

# ==========================================
# 3. مراقب الصفقات الذكي (+40% تأمين / 2x / 5x / 20x / SL -20%)
# ==========================================
def monitor_active_trades():
    trades = load_json(TRADES_FILE, [])
    if not trades:
        return

    updated_trades = []
    alerts = []

    for trade in trades:
        if trade.get("status") == "closed":
            updated_trades.append(trade)
            continue

        ca = trade.get("ca", "").strip()
        entry_price = float(trade.get("entry_price") or 0)
        symbol = trade.get("symbol", "TOKEN")
        dex = trade.get("dex", "PUMPSWAP")
        strategy = trade.get("strategy", "EARLY_GEM")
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
                        mult = curr_price / entry_price
                        pct = (mult - 1) * 100
                        dex_url = f"https://dexscreener.com/solana/{ca}"
                        be_active = "be_armed" in alerted

                        # 1) ضربة اليانصيب 20x
                        if mult >= 20.0 and "20x" not in alerted:
                            alerts.append(
                                f"💎 <b>ضربة اليانصيب (20x) تحققت! — {symbol} ({dex})</b>\n"
                                f"• دخولك: <code>{fmt_price(entry_price)}$</code> ⬅️ الآن: <code>{fmt_price(curr_price)}$</code> (<b>+{pct:,.0f}%</b>)\n"
                                f"• <b>القرار:</b> اجنِ أرباحك الآن واستمتع بالمضاعفات! 🚀\n"
                                f"🔗 <a href='{dex_url}'>افتح الشارت للبيع فوراً</a>"
                            )
                            alerted.append("20x")
                            record_closed_trade(symbol, dex, strategy, entry_price, curr_price, secured_2x=True)
                            trade["status"] = "closed"

                        # 2) الهدف الثاني 5x
                        elif mult >= 5.0 and "5x" not in alerted:
                            alerts.append(
                                f"🚀 <b>الهدف الثاني (5x) تحقق! — {symbol} ({dex})</b>\n"
                                f"• دخولك: <code>{fmt_price(entry_price)}$</code> ⬅️ الآن: <code>{fmt_price(curr_price)}$</code> (<b>+{pct:,.0f}%</b>)\n"
                                f"• <b>القرار:</b> بع <b>25%</b> من الكمية الآن واترك الباقي لـ 20x!\n"
                                f"🔗 <a href='{dex_url}'>افتح الشارت للبيع</a>"
                            )
                            alerted.append("5x")

                        # 3) هدف تأمين رأس المال 2x
                        elif mult >= 2.0 and "2x" not in alerted:
                            alerts.append(
                                f"🎯 <b>مبروك! هدف تأمين رأس المال (2x) تحقق! — {symbol} ({dex})</b>\n"
                                f"• دخولك: <code>{fmt_price(entry_price)}$</code> ⬅️ الآن: <code>{fmt_price(curr_price)}$</code> (<b>+{pct:,.0f}%</b>)\n"
                                f"• <b>القرار:</b> بع <b>50%</b> الآن لاسترداد رأس مالك (<b>{ENTRY_AMOUNT}$</b>) وأكمل مجاناً!\n"
                                f"🔗 <a href='{dex_url}'>افتح الشارت للبيع</a>"
                            )
                            alerted.append("2x")

                        # 4) تفعيل درع التعادل عند +40% (Trailing Break-Even)
                        elif mult >= 1.40 and "be_armed" not in alerted and "2x" not in alerted:
                            alerts.append(
                                f"🛡️ <b>تم تفعيل درع التعادل (+40%) — {symbol} ({dex})</b>\n"
                                f"• السعر الآن: <code>{fmt_price(curr_price)}$</code> (<b>+{pct:.1f}%</b>)\n"
                                f"• <b>القرار:</b> تم رفع وقف الخسارة لنقطة الدخول (<code>{fmt_price(entry_price)}$</code>) لحماية صفقتك من الخسارة."
                            )
                            alerted.append("be_armed")

                        # 5) الخروج عند نقطة التعادل إذا ارتد السعر بعد وصوله +40%
                        elif be_active and "2x" not in alerted and mult <= 1.02 and "sl" not in alerted:
                            alerts.append(
                                f"🔒 <b>إغلاق على نقطة التعادل (Break-Even) — {symbol} ({dex})</b>\n"
                                f"• ارتد السعر لنقطة الدخول <code>{fmt_price(curr_price)}$</code> بعد تحقيق +40%، تم الخروج بدون خسارة!"
                            )
                            alerted.append("sl")
                            record_closed_trade(symbol, dex, strategy, entry_price, curr_price, is_be=True)
                            trade["status"] = "closed"

                        # 6) وقف الخسارة الذكي -20% (بدلاً من -35% لتقليص الخسائر)
                        elif mult <= 0.80 and "sl" not in alerted:
                            secured_2x = "2x" in alerted
                            if secured_2x:
                                alerts.append(
                                    f"🔒 <b>إغلاق متبقي صفقة {symbol} ({dex}) بعد تأمين رأس المال عند 2x</b>\n"
                                    f"• تم سحب رأس مالك مسبقاً عند 2x، والصفقة مسجلة كصفقة رابحة مؤمّنة في <code>/stats</code>."
                                )
                            else:
                                alerts.append(
                                    f"🛑 <b>تنبيه وقف الخسارة السريع (-20%) — {symbol} ({dex})</b>\n"
                                    f"• دخولك: <code>{fmt_price(entry_price)}$</code> ⬅️ الآن: <code>{fmt_price(curr_price)}$</code> (<b>{pct:.1f}%</b>)\n"
                                    f"• <b>القرار:</b> اخرج فوراً لحماية 80% من رأس المال.\n"
                                    f"🔗 <a href='{dex_url}'>افتح الشارت</a>"
                                )
                            alerted.append("sl")
                            record_closed_trade(symbol, dex, strategy, entry_price, curr_price, secured_2x=secured_2x)
                            trade["status"] = "closed"

                        trade["alerted"] = alerted
        except Exception:
            pass

        updated_trades.append(trade)

    save_json(TRADES_FILE, updated_trades)
    if alerts:
        send_telegram("🔔 <b>تنبيه عاجل من مراقب صفقاتك:</b>\n\n" + "\n\n".join(alerts))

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
                "params": [pair_addr, {"limit": 12}]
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
    # تصفية: الاعتماد فقط على المحافظ التي أثبتت نجاحها مرتين على الأقل (wins >= 2)
    proven_wallets = [w for w, info in wallets_db.items() if info.get("wins", 0) >= 2]
    active_wallets = (proven_wallets if len(proven_wallets) >= 5 else list(wallets_db.keys()))[:15]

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
# 5. فحص أمان العقد والمطلعين وقفل السيولة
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
        return "عملة متماسكة بنسبة سيولة صحية وخالية من شبكات المطلعين ذات زخم شرائي متوازن."
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
        prompt = (
            f"أنت خبير عملات ميم على Solana. اكتب تقييماً حاسماً من سطرين بالعربية لعملة {t['symbol']}: "
            f"ماركت كاب {t['mc']:,.0f}$، سيولة {t['liq']:,.0f}$ (نسبة {t['liq_ratio']:.0f}% من MC)، عمر {t['age_mins']:.0f} دقيقة، "
            f"شراء آخر 5 دقائق {t['buy_ratio_5m']}%، تغير 5د {t['change_5m']}%. "
            f"اذكر فرصة المضاعفات والمخاطرة باختصار شديد بدون مقدمات."
        )
        res = requests.post(url, json={"contents": [{"parts": [{"text": prompt}]}]}, timeout=15)
        if res.status_code == 200:
            return res.json()["candidates"][0]["content"]["parts"][0]["text"].strip().replace("\n", " ")
    except Exception:
        pass
    return "رصد ذكي بنسبة سيولة مرتفعة مقارنة بالماركت كاب مع تفوق واضح للمشترين."

# ==========================================
# 6. المحرك الرئيسي (الفلترة الذكية V5.4)
# ==========================================
def run_hybrid_radar():
    check_telegram_commands()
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

                # تجميع العملات الناجحة لتغذية قاعدة بيانات المحافظ الرابحة
                if change_1h >= 50 and liq >= 12000 and age_hours <= 12:
                    all_valid_pairs.append(pair)

                if price <= 0 or mc <= 0 or not should_notify(ca, price, history):
                    continue

                matched_wallets = smart_wallet_hits.get(ca, [])
                is_wallet_pick = len(matched_wallets) > 0

                # 1. فلتر العمر الذهبي: تجاوز أول 25 دقيقة (منطقة فخاخ المطورين) وحتى 5 ساعات
                min_age = 15 if is_wallet_pick else 25
                if age_mins < min_age or age_hours > 5.0:
                    continue

                # 2. فلتر السيولة الذكي (10,000$ + نسبة سيولة لا تقل عن 15% من الماركت كاب)
                min_req_liq = 8000 if is_wallet_pick else MIN_LIQUIDITY
                liq_to_mc_ratio = liq / mc
                max_mc = 350000 if is_wallet_pick else 200000

                if liq < min_req_liq or liq_to_mc_ratio < 0.15:
                    continue
                if mc < 30000 or mc > max_mc:
                    continue

                # 3. فلتر منع الدخول في القمم (Anti-FOMO) أو العملات المنهارة
                if change_5m < -2.0 or change_5m > 45.0 or change_1h < 0.0:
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

                # 4. فلتر جودة التدفق وتفوق المشترين الحقيقي
                if total_5m < 12 or total_1h < 35 or vol_5m < 2500:
                    continue
                if buys_5m < sells_5m * 1.4:
                    continue

                buy_ratio_5m = round((buys_5m / total_5m) * 100)
                buy_ratio_1h = round((buys_1h / total_1h) * 100)
                if buy_ratio_5m < 58 or buy_ratio_1h < 56:
                    continue

                # فحص أمان العقد وقفل السيولة للعملات دون الساعة
                is_safe, safety_text = check_rugcheck_strict(ca, require_full_lock=(age_mins < 60))
                if not is_safe:
                    continue

                base = pair.get("baseToken") or {}
                liq_bonus = (liq_to_mc_ratio * 200)
                score = liq_bonus + (len(matched_wallets) * 180) + (buy_ratio_5m * 1.5) + (vol_5m / 800)

                final_gems.append({
                    "ca": ca,
                    "name": base.get("name", "Unknown"),
                    "symbol": base.get("symbol", "GEM"),
                    "dex": pair.get("dexId", "PUMPSWAP").upper(),
                    "price": price,
                    "mc": mc,
                    "liq": liq,
                    "liq_ratio": round(liq_to_mc_ratio * 100, 1),
                    "age_mins": age_mins,
                    "age": age_hours,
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
        print(f"تم فحص {len(ca_list)} عملة وتحديث {len(updated_wallets)} محفظة. لا توجد عملات مطابقة لشروط الأمان والسيولة حالياً.")
        return

    cairo_tz = timezone(timedelta(hours=2))
    now_str = datetime.now(cairo_tz).strftime("%d-%m-%Y %H:%M")

    header = (
        f"🎰 <b>رادار الجواهر الذكي (V5.4) — ({len(top_gems)}) فرص مفلترة</b>\n"
        f"💼 <b>خطة محفظة الـ {PORTFOLIO_TOTAL}$:</b> ادخل بـ <b>{ENTRY_AMOUNT}$</b> فقط | المحافظ الموثوقة: <b>{len(updated_wallets)}</b> | <code>{now_str}</code>"
    )
    send_telegram(header)

    for idx, t in enumerate(top_gems, 1):
        ai_note = get_ai_analysis(t)
        p_be = t["price"] * 1.4
        p_2x = t["price"] * 2
        p_5x = t["price"] * 5
        p_20x = t["price"] * 20
        p_sl = t["price"] * 0.80

        dex_url = f"https://dexscreener.com/solana/{t['ca']}"
        rug_url = f"https://rugcheck.xyz/tokens/{t['ca']}"

        if t["smart_wallets"]:
            w_sample = t["smart_wallets"][0]
            gmgn_url = f"https://gmgn.ai/sol/address/{w_sample}"
            source_tag = f"🐋 <b>إشارة محفظة رابحة ({len(t['smart_wallets'])}):</b> <a href='{gmgn_url}'>{w_sample[:6]}...{w_sample[-4:]}</a>"
            strat_name = "SMART_WALLET"
        else:
            source_tag = f"💎 <b>زخم متوازن:</b> سيولة قوية ({t['liq_ratio']}% من الماركت كاب)"
            strat_name = "BALANCED_GEM"

        auto_open_trade(t["ca"], t["symbol"], t["dex"], t["price"], strat_name)

        age_display = f"{t['age_mins']:.0f} دقيقة" if t["age_mins"] < 60 else f"{t['age']} ساعة"

        block = (
            f"<b>{idx}) 🔥 {t['symbol']} ({t['name']}) | منصة: {t['dex']}</b>\n"
            f"• {source_tag}\n"
            f"• <b>عقد العملة (CA – اضغط للنسخ):</b>\n<code>{t['ca']}</code>\n"
            f"• <b>سعر الدخول المقترح:</b> <code>{fmt_price(t['price'])}$</code> (5د: <b>{t['change_5m']:+.1f}%</b> | 1س: <b>{t['change_1h']:+.1f}%</b>)\n"
            f"• <b>الماركت كاب (MC):</b> <b>{t['mc']:,.0f}$</b> | <b>السيولة:</b> {t['liq']:,.0f}$ (<b>{t['liq_ratio']}%</b>) | <b>العمر:</b> {age_display}\n"
            f"• <b>تدفق السيولة:</b> 5د شراء <b>{t['buy_ratio_5m']}%</b> ({t['vol_5m']:,.0f}$) | 1س شراء <b>{t['buy_ratio_1h']}%</b> ({t['buys_1h']} شراء / {t['sells_1h']} بيع)\n"
            f"• <b>درع الأمان (RugCheck):</b> 🛡️ {t['safety']}\n"
            f"• <b>قراءة الرادار:</b> {ai_note}\n"
            f"🎯 <b>خطة الإدارة الذكية (مراقبة تلقائية مفعّلة 📡):</b>\n"
            f"  🛡️ <b>تفعيل درع التعادل (+40%):</b> عند <code>{fmt_price(p_be)}$</code> (يرفع وقف الخسارة لنقطة الدخول)\n"
            f"  1️⃣ <b>تأمين رأس المال (2x):</b> بيع 50% عند <code>{fmt_price(p_2x)}$</code> (تسترد الـ {ENTRY_AMOUNT}$ وتكمل مجاناً)\n"
            f"  2️⃣ <b>جني ربح أول (5x):</b> بيع 25% عند <code>{fmt_price(p_5x)}$</code>\n"
            f"  3️⃣ <b>ضربة اليانصيب (20x 🚀):</b> اترك الـ 25% المتبقية من <code>{fmt_price(p_20x)}$</code>\n"
            f"  🛑 <b>وقف الخسارة السريع:</b> <code>{fmt_price(p_sl)}$</code> (-20%)\n"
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
