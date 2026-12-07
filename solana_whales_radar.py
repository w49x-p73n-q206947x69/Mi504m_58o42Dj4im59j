import os
import json
import time
import requests
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    from zoneinfo import ZoneInfo
    CAIRO_TZ = ZoneInfo("Africa/Cairo")
except Exception:
    CAIRO_TZ = timezone(timedelta(hours=2))

# ==========================================
# إعدادات المفاتيح والخطة المالية (V6.0 - الصيد التلقائي لمحافظ الـ 100$ + توازن الفرص)
# ==========================================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
SOLANA_RPC = os.getenv("SOLANA_RPC_URL") or "https://api.mainnet-beta.solana.com"

PORTFOLIO_TOTAL = 100
ENTRY_AMOUNT = 10          # 10 طلقات × 10$
MIN_LIQUIDITY = 8500       # الحد الأدنى للسيولة 8,500$ (مع شرط نسبة 10% من MC)
FEE_PCT = 2.0              # خصم تقديري 2% لرسوم الشبكة والمنصة
HISTORY_FILE = "sent_tokens.json"
WALLETS_FILE = "smart_wallets.json"
VIP_WALLETS_FILE = "vip_wallets.json"
TRADES_FILE = "my_trades.json"
STATS_FILE = "stats.json"
LOCK_FILE = "radar.lock"
COOLDOWN_SECONDS = 21600   # منع تكرار إرسال نفس العملة لمدة 6 ساعات

SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
IGNORED_MINTS = {SOL_MINT, USDC_MINT, USDT_MINT}

# ==========================================
# 1. أدوات المساعدة والكتابة الذرية الآمنة
# ==========================================
def now_cairo_str(fmt="%Y-%m-%d %H:%M"):
    return datetime.now(CAIRO_TZ).strftime(fmt)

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
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, path)

def acquire_lock():
    if os.path.exists(LOCK_FILE):
        try:
            if time.time() - os.path.getmtime(LOCK_FILE) < 120:
                return False
        except Exception:
            pass
    try:
        with open(LOCK_FILE, "w") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass
    return True

def release_lock():
    try:
        if os.path.exists(LOCK_FILE):
            os.remove(LOCK_FILE)
    except Exception:
        pass

def should_notify(ca, history):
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
        }, timeout=12)
    except Exception:
        pass

def get_tokens_batch_info(ca_list):
    result_map = {}
    unique_cas = list(dict.fromkeys([c.strip() for c in ca_list if c and c.strip()]))
    for i in range(0, len(unique_cas), 30):
        batch = ",".join(unique_cas[i:i+30])
        try:
            res = requests.get(f"https://api.dexscreener.com/latest/dex/tokens/{batch}", timeout=12)
            if res.status_code == 200:
                pairs = [p for p in (res.json().get("pairs") or []) if p.get("chainId") == "solana"]
                for p in pairs:
                    ca = (p.get("baseToken") or {}).get("address")
                    if not ca:
                        continue
                    liq = float((p.get("liquidity") or {}).get("usd", 0))
                    if ca not in result_map or liq > result_map[ca]["liq"]:
                        result_map[ca] = {
                            "price": float(p.get("priceUsd") or 0),
                            "symbol": (p.get("baseToken") or {}).get("symbol", "TOKEN"),
                            "dex": p.get("dexId", "PUMPSWAP").upper(),
                            "liq": liq
                        }
        except Exception:
            continue
    return result_map

def get_token_live_info(ca):
    info = get_tokens_batch_info([ca]).get(ca)
    if info:
        return info["price"], info["symbol"], info["dex"]
    return 0.0, "TOKEN", "PUMPSWAP"

# ==========================================
# 2. نظام الإحصائيات + المحافظ التاريخية VIP + أوامر تليجرام
# ==========================================
def init_stats():
    return {
        "last_update_id": 0,
        "closed_trades": []
    }

def auto_open_trade(ca, symbol, dex, entry_price, strategy):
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
        "opened_at": now_cairo_str()
    })
    save_json(TRADES_FILE, trades)

def record_closed_trade(symbol, dex, strategy, entry_price, exit_price, secured_2x=False, is_be=False):
    stats = load_json(STATS_FILE, init_stats())
    raw_pct = ((exit_price - entry_price) / entry_price) * 100

    if secured_2x:
        blended_pct = (100.0 * 0.5) + (raw_pct * 0.5)
        net_pct = round(blended_pct - FEE_PCT, 2)
    elif is_be:
        net_pct = round(max(raw_pct, 0.0) - FEE_PCT, 2)
    else:
        net_pct = round(raw_pct - FEE_PCT, 2)

    if net_pct > 4.0:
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
        "closed_at": now_cairo_str()
    })
    save_json(STATS_FILE, stats)

def build_open_trades_report():
    trades = load_json(TRADES_FILE, [])
    open_trades = [t for t in trades if t.get("status") == "open"]

    if not open_trades:
        return "📭 <b>لا توجد صفقات مفتوحة حالياً.</b>\nسيتم فتح الصفقات تلقائياً مع أول جوهرة يرصدها الرادار، أو يمكنك إضافتها بأمر:\n<code>/buy عقد_العملة سعر_الدخول</code>"

    live_map = get_tokens_batch_info([t.get("ca", "") for t in open_trades])
    lines = [f"📡 <b>الصفقات المفتوحة قيد المراقبة ({len(open_trades)}):</b>\n"]

    for idx, t in enumerate(open_trades, 1):
        ca = t.get("ca", "")
        symbol = t.get("symbol", "TOKEN")
        entry = float(t.get("entry_price") or 0)
        curr = (live_map.get(ca) or {}).get("price", 0)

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
            "📊 <b>التقرير الإحصائي الدائم بعد خصم العمولات — Solana Sniper V6.0</b>\n\n"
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
        s = t.get("strategy", "BALANCED_GEM")
        strat_map.setdefault(s, []).append(t)

    strat_lines = []
    for s, s_trades in strat_map.items():
        sw = len([x for x in s_trades if x["outcome"] == "win"])
        sl = len([x for x in s_trades if x["outcome"] == "loss"])
        s_rate = round((sw / len(s_trades)) * 100)
        s_net = round(sum(x["net_pct"] for x in s_trades), 2)
        strat_lines.append(f"• {s}: {sw}W/{sl}L ({s_rate}%) | <b>{s_net:+.2f}%</b>")

    return (
        f"📊 <b>التقرير الإحصائي الدائم بعد خصم العمولات — Solana Sniper V6.0</b>\n\n"
        f"• إجمالي الصفقات المغلقة: <b>{total}</b> (ربح: <b>{len(wins)}</b> ✅ | خسارة: <b>{len(losses)}</b> 🔴 | تعادل: <b>{len(breakevens)}</b> 🔒)\n"
        f"• صفقات مفتوحة حالياً: <b>{open_count}</b> ⏳\n"
        f"• نسبة النجاح الصافية: <b>{win_rate}%</b>\n"
        f"• صافي الربح التراكمي (بعد خصم {FEE_PCT}% رسوم): <b>{total_net_pct:+.2f}%</b>\n"
        f"• متوسط الصفقة الرابحة: <b>{avg_win:+.2f}%</b> | الخاسرة: <b>{avg_loss:+.2f}%</b>\n\n"
        f"🏛️ <b>الأداء حسب المنصة:</b>\n" + "\n".join(dex_lines) + "\n\n"
        f"🎯 <b>أبرز الاستراتيجيات:</b>\n" + "\n".join(strat_lines)
    )

def handle_add_vip_command(parts):
    if len(parts) < 2:
        send_telegram("⚠️ الصيغة الصحيحة:\n<code>/add_vip عنوان_المحفظة اسم_مميز</code>")
        return
    addr = parts[1].strip()
    if len(addr) < 32 or len(addr) > 48:
        send_telegram("❌ عنوان محفظة Solana غير صحيح.")
        return
    label = " ".join(parts[2:]).strip() if len(parts) >= 3 else f"VIP_{addr[:4]}"
    vips = load_json(VIP_WALLETS_FILE, {})
    vips[addr] = {
        "label": label,
        "added_at": now_cairo_str()
    }
    save_json(VIP_WALLETS_FILE, vips)
    send_telegram(
        f"👑 <b>تمت إضافة المحفظة التاريخية لقائمة المراقبة الدائمة!</b>\n"
        f"• الاسم: <b>{label}</b>\n"
        f"• العنوان: <code>{addr}</code>\n"
        f"• إجمالي المحافظ التاريخية المراقبة: <b>{len(vips)}</b>"
    )

def handle_del_vip_command(parts):
    if len(parts) < 2:
        send_telegram("⚠️ اكتب عنوان المحفظة لحذفها:\n<code>/del_vip عنوان_المحفظة</code>")
        return
    addr = parts[1].strip()
    vips = load_json(VIP_WALLETS_FILE, {})
    if addr in vips:
        removed = vips.pop(addr)
        save_json(VIP_WALLETS_FILE, vips)
        send_telegram(f"🗑️ تم حذف المحفظة <b>{removed.get('label', addr[:6])}</b> من القائمة التاريخية.")
    else:
        send_telegram("❌ هذه المحفظة غير موجودة في قائمة VIP.")

def build_vips_report():
    vips = load_json(VIP_WALLETS_FILE, {})
    if not vips:
        return "👑 <b>قائمة المحافظ التاريخية (VIP) قيد البناء التلقائي حالياً...</b>\nسيقوم البوت بإضافة محافظ الـ 100$ الرابحة تلقائياً فور رصد صفقاتها الكبرى."
    lines = [f"👑 <b>قائمة المحافظ التاريخية قيد المراقبة الدائمة ({len(vips)}):</b>\n"]
    for idx, (addr, info) in enumerate(vips.items(), 1):
        label = info.get("label", "VIP")
        gmgn_url = f"https://gmgn.ai/sol/address/{addr}"
        lines.append(f"{idx}) <b>{label}</b>: <a href='{gmgn_url}'>{addr[:6]}...{addr[-4:]}</a> ({info.get('added_at', '-')})")
    return "\n".join(lines)

def handle_buy_command(parts):
    if len(parts) < 2:
        send_telegram("⚠️ الصيغة الصحيحة:\n<code>/buy عقد_العملة سعر_الدخول</code>")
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
            "opened_at": now_cairo_str()
        })
    save_json(TRADES_FILE, trades)
    send_telegram(
        f"✅ <b>تم تسجيل صفقة {symbol} ({dex}) بنجاح!</b>\n"
        f"• سعر الدخول: <code>{fmt_price(entry_price)}$</code>"
    )

def handle_sell_command(parts):
    if len(parts) < 2:
        send_telegram("⚠️ اكتب رمز العملة أو عقدها للإغلاق، مثال:\n<code>/sell SCHROD</code>")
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
            strategy = t.get("strategy", "BALANCED_GEM")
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
        res = requests.get(url, params={"offset": last_id + 1, "timeout": 4}, timeout=8)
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
                elif cmd in ["/add_vip", "add_vip", "اضافة_محفظة"]:
                    handle_add_vip_command(parts)
                elif cmd in ["/del_vip", "del_vip", "حذف_محفظة"]:
                    handle_del_vip_command(parts)
                elif cmd in ["/vips", "vips", "المحافظ"]:
                    send_telegram(build_vips_report())

            if max_id > last_id:
                stats["last_update_id"] = max_id
                save_json(STATS_FILE, stats)
    except Exception:
        pass

# ==========================================
# 3. مراقب الصفقات المجمّع (مع منع تكرار أي هدف)
# ==========================================
def monitor_active_trades():
    trades = load_json(TRADES_FILE, [])
    open_cas = [t.get("ca", "").strip() for t in trades if t.get("status") == "open" and t.get("ca")]
    if not open_cas:
        return

    live_data = get_tokens_batch_info(open_cas)
    updated_trades = []
    alerts = []
    state_changed = False

    for trade in trades:
        if trade.get("status") == "closed":
            updated_trades.append(trade)
            continue

        ca = trade.get("ca", "").strip()
        entry_price = float(trade.get("entry_price") or 0)
        symbol = trade.get("symbol", "TOKEN")
        dex = trade.get("dex", "PUMPSWAP")
        strategy = trade.get("strategy", "BALANCED_GEM")
        alerted = list(dict.fromkeys(trade.get("alerted", [])))

        token_info = live_data.get(ca)
        if not token_info or entry_price <= 0:
            updated_trades.append(trade)
            continue

        curr_price = token_info["price"]
        symbol = token_info["symbol"] or symbol
        dex = token_info["dex"] or dex
        trade["symbol"] = symbol
        trade["dex"] = dex

        if curr_price > 0:
            mult = curr_price / entry_price
            pct = (mult - 1) * 100
            dex_url = f"https://dexscreener.com/solana/{ca}"
            be_active = "be_armed" in alerted

            if mult >= 20.0 and "20x" not in alerted:
                alerts.append(
                    f"💎 <b>ضربة اليانصيب (20x) تحققت! — {symbol} ({dex})</b>\n"
                    f"• دخولك: <code>{fmt_price(entry_price)}$</code> ⬅️ الآن: <code>{fmt_price(curr_price)}$</code> (<b>+{pct:,.0f}%</b>)\n"
                    f"• <b>القرار:</b> اجنِ أرباحك الآن واستمتع بالمضاعفات! 🚀\n"
                    f"🔗 <a href='{dex_url}'>افتح الشارت للبيع فوراً</a>"
                )
                alerted.extend(["2x", "5x", "20x"])
                record_closed_trade(symbol, dex, strategy, entry_price, curr_price, secured_2x=True)
                trade["status"] = "closed"
                state_changed = True

            elif mult >= 5.0 and "5x" not in alerted:
                alerts.append(
                    f"🚀 <b>الهدف الثاني (5x) تحقق! — {symbol} ({dex})</b>\n"
                    f"• دخولك: <code>{fmt_price(entry_price)}$</code> ⬅️ الآن: <code>{fmt_price(curr_price)}$</code> (<b>+{pct:,.0f}%</b>)\n"
                    f"• <b>القرار:</b> بع <b>25%</b> من الكمية الآن واترك الباقي لـ 20x!\n"
                    f"🔗 <a href='{dex_url}'>افتح الشارت للبيع</a>"
                )
                alerted.extend(["2x", "5x"])
                state_changed = True

            elif mult >= 2.0 and "2x" not in alerted:
                alerts.append(
                    f"🎯 <b>مبروك! هدف تأمين رأس المال (2x) تحقق! — {symbol} ({dex})</b>\n"
                    f"• دخولك: <code>{fmt_price(entry_price)}$</code> ⬅️ الآن: <code>{fmt_price(curr_price)}$</code> (<b>+{pct:,.0f}%</b>)\n"
                    f"• <b>القرار:</b> بع <b>50%</b> الآن لاسترداد رأس مالك (<b>{ENTRY_AMOUNT}$</b>) وأكمل مجاناً!\n"
                    f"🔗 <a href='{dex_url}'>افتح الشارت للبيع</a>"
                )
                alerted.append("2x")
                state_changed = True

            elif mult >= 1.50 and "be_armed" not in alerted and "2x" not in alerted:
                alerts.append(
                    f"🛡️ <b>تم تفعيل درع حماية الربح (+50%) — {symbol} ({dex})</b>\n"
                    f"• السعر الآن: <code>{fmt_price(curr_price)}$</code> (<b>+{pct:.1f}%</b>)\n"
                    f"• <b>القرار:</b> تم تأمين الصفقة عند <b>+8%</b> لتغطية الرسوم والانزلاق السعري."
                )
                alerted.append("be_armed")
                state_changed = True

            elif be_active and "2x" not in alerted and mult <= 1.08 and "sl" not in alerted:
                alerts.append(
                    f"🔒 <b>إغلاق مؤمّن بربح (+8%) — {symbol} ({dex})</b>\n"
                    f"• ارتد السعر لـ <code>{fmt_price(curr_price)}$</code> بعد تحقيق +50%، تم الخروج بربح صافي يغطي الرسوم!"
                )
                alerted.append("sl")
                record_closed_trade(symbol, dex, strategy, entry_price, curr_price, is_be=True)
                trade["status"] = "closed"
                state_changed = True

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
                state_changed = True

            trade["alerted"] = list(dict.fromkeys(alerted))

        updated_trades.append(trade)

    if state_changed:
        save_json(TRADES_FILE, updated_trades)
    if alerts:
        send_telegram("🔔 <b>تنبيه عاجل من مراقب صفقاتك:</b>\n\n" + "\n\n".join(alerts))

# ==========================================
# 4. محرك المحافظ الرابحة + الصيد التلقائي لمحافظ الـ 100$ (Auto-VIP)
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
        res = requests.post(SOLANA_RPC, json=batch_payload, timeout=12)
        if res.status_code == 200 and isinstance(res.json(), list):
            return [item.get("result") for item in res.json() if item.get("result")]
    except Exception:
        pass
    return []

def discover_winning_wallets(top_pairs, wallets_db, vip_db):
    now_ts = time.time()
    wallets_db = {
        w: info for w, info in wallets_db.items()
        if (now_ts - info.get("last_seen", 0)) < (10 * 86400)
    }

    for pair in top_pairs[:6]:
        pair_addr = pair.get("pairAddress")
        target_ca = (pair.get("baseToken") or {}).get("address")
        curr_tok = (pair.get("baseToken") or {}).get("symbol", "GEM")
        created_ms = pair.get("pairCreatedAt") or 0
        created_sec = created_ms / 1000.0
        change_24h = float((pair.get("priceChange") or {}).get("h24") or 0)
        mc = float(pair.get("marketCap") or pair.get("fdv") or 0)

        if not pair_addr or not target_ca or created_sec <= 0:
            continue

        try:
            payload = {
                "jsonrpc": "2.0", "id": 1,
                "method": "getSignaturesForAddress",
                "params": [pair_addr, {"limit": 30}]
            }
            res = requests.post(SOLANA_RPC, json=payload, timeout=8).json()
            raw_sigs = res.get("result") or []

            early_sigs = [
                s["signature"] for s in raw_sigs
                if not s.get("err") and s.get("blockTime")
                and 0 <= (s["blockTime"] - created_sec) <= 1800
            ][:10]

            tx_results = rpc_batch_transactions(early_sigs)
            for result in tx_results:
                meta = result.get("meta") or {}
                pre_tb = meta.get("preTokenBalances") or []
                post_tb = meta.get("postTokenBalances") or []
                pre_sol = meta.get("preBalances") or []
                post_sol = meta.get("postBalances") or []
                keys = (result.get("transaction") or {}).get("message", {}).get("accountKeys", [])

                # حساب كمية SOL المدفوعة من المشتري في الصفقة
                sol_spent = 0.0
                if pre_sol and post_sol and len(pre_sol) == len(post_sol):
                    sol_spent = max((pre_sol[0] - post_sol[0]) / 1e9, 0.0)

                pre_map = {}
                for tb in pre_tb:
                    if tb.get("mint") == target_ca and tb.get("owner"):
                        owner = tb["owner"]
                        amt = float((tb.get("uiTokenAmount") or {}).get("uiAmount") or 0)
                        pre_map[owner] = pre_map.get(owner, 0.0) + amt

                for tb in post_tb:
                    if tb.get("mint") == target_ca and tb.get("owner"):
                        owner = tb["owner"]
                        if owner == pair_addr or len(owner) < 32:
                            continue
                        post_amt = float((tb.get("uiTokenAmount") or {}).get("uiAmount") or 0)
                        pre_amt = pre_map.get(owner, 0.0)

                        if post_amt > 0 and pre_amt == 0:
                            # صيد تلقائي لمحافظ الـ 100$ (0.2 إلى 3.5 SOL) في العملات المنفجرة (+150% أو MC > 250K)
                            if (0.2 <= sol_spent <= 3.5) and (change_24h >= 150 or mc >= 250000):
                                if owner not in vip_db and len(vip_db) < 30:
                                    vip_db[owner] = {
                                        "label": f"AutoVIP_{curr_tok} ({sol_spent:.2f} SOL)",
                                        "added_at": now_cairo_str()
                                    }

                            if owner not in wallets_db:
                                wallets_db[owner] = {
                                    "wins": 1,
                                    "last_seen": now_ts,
                                    "sample_token": curr_tok
                                }
                            else:
                                if wallets_db[owner].get("sample_token") != curr_tok:
                                    wallets_db[owner]["wins"] = wallets_db[owner].get("wins", 1) + 1
                                    wallets_db[owner]["sample_token"] = curr_tok
                                wallets_db[owner]["last_seen"] = now_ts
        except Exception:
            continue

    sorted_w = sorted(
        wallets_db.items(),
        key=lambda x: (x[1].get("wins", 0), x[1].get("last_seen", 0)),
        reverse=True
    )
    return dict(sorted_w[:45]), vip_db

def _check_single_wallet(wallet, is_vip=False):
    found_mints = []
    try:
        payload = {
            "jsonrpc": "2.0", "id": 1,
            "method": "getSignaturesForAddress",
            "params": [wallet, {"limit": 10}]
        }
        res = requests.post(SOLANA_RPC, json=payload, timeout=7).json()
        raw_sigs = res.get("result") or []

        if not is_vip:
            recent_5m = [s for s in raw_sigs if (time.time() - (s.get("blockTime") or 0) <= 300)]
            if len(recent_5m) >= 8:
                return wallet, []

        lookback = 7200 if is_vip else 3600
        sigs = [s["signature"] for s in raw_sigs
                if not s.get("err") and (time.time() - (s.get("blockTime") or 0) <= lookback)][:4]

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
                        found_mints.append(mint)
    except Exception:
        pass
    return wallet, found_mints

def scan_all_smart_wallets(wallets_db, vip_db):
    smart_buys = {}
    vip_buys = {}

    proven_wallets = [w for w, info in wallets_db.items() if info.get("wins", 0) >= 2]
    regular_wallets = (proven_wallets if len(proven_wallets) >= 5 else list(wallets_db.keys()))[:14]
    vip_list = list(vip_db.keys())[:18]

    tasks = [(w, True) for w in vip_list] + [(w, False) for w in regular_wallets if w not in vip_db]
    if not tasks:
        return {}, {}

    with ThreadPoolExecutor(max_workers=6) as executor:
        future_map = {executor.submit(_check_single_wallet, w, is_v): (w, is_v) for w, is_v in tasks}
        for future in as_completed(future_map):
            wallet, mints = future.result()
            _, is_v = future_map[future]
            for m in mints:
                if is_v:
                    vip_buys.setdefault(m, set()).add(wallet)
                else:
                    smart_buys.setdefault(m, set()).add(wallet)

    return {k: list(v) for k, v in smart_buys.items()}, {k: list(v) for k, v in vip_buys.items()}

# ==========================================
# 5. فحص أمان العقد الصارم
# ==========================================
def check_rugcheck_strict(ca, require_full_lock=False):
    try:
        url = f"https://api.rugcheck.xyz/v1/tokens/{ca}/report"
        res = requests.get(url, timeout=10)
        if res.status_code == 200:
            data = res.json()
            score = data.get("score", 9999)
            risks = data.get("risks") or []
            token_meta = data.get("token") or {}

            if token_meta.get("freezeAuthority") is not None:
                return False, "مرفوض (صلاحية التجميد Freeze مفعّلة)"
            if token_meta.get("mintAuthority") is not None:
                return False, "مرفوض (صلاحية الطباعة Mint مفعّلة)"

            if data.get("tokenProgram") == TOKEN_2022_PROGRAM:
                for ext in (data.get("token_extensions") or []):
                    if "TransferFee" in str(ext):
                        return False, "مرفوض (عملة Token-2022 بضريبة تحويل)"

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

            if require_full_lock and lp_locked_pct < 90:
                return False, f"مرفوض (السيولة غير مقفولة بالكامل: {lp_locked_pct:.0f}%)"

            high_risks = [r for r in risks if r.get("level") in ["danger", "error"]]
            if not high_risks and score <= 1000:
                lock_txt = f"سيولة مقفولة {lp_locked_pct:.0f}%" if lp_locked_pct > 0 else "عقد نظيف"
                return True, f"ممتاز ({lock_txt} | 0 Insiders | No Freeze)"
        return False, "غير آمن"
    except Exception:
        return False, "تعذر الفحص"

def get_ai_analysis(t):
    if not GEMINI_API_KEY:
        return "عملة نظيفة بدون صلاحيات تجميد وبنسبة سيولة متماسكة وتفوق واضح للمشترين."
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
        vip_note = "تم رصد دخول محفظة حوت تاريخية (Diamond Hands) عليها! " if t.get("vip_wallets") else ""
        prompt = (
            f"أنت خبير عملات ميم على Solana. {vip_note}اكتب تقييماً حاسماً من سطرين بالعربية لعملة {t['symbol']}: "
            f"ماركت كاب {t['mc']:,.0f}$، سيولة {t['liq']:,.0f}$ (نسبة {t['liq_ratio']:.0f}% من MC)، عمر {t['age_mins']:.0f} دقيقة، "
            f"شراء آخر 5 دقائق {t['buy_ratio_5m']}%، تغير 5د {t['change_5m']}%. "
            f"اذكر فرصة المضاعفات والمخاطرة باختصار شديد بدون مقدمات."
        )
        res = requests.post(url, json={"contents": [{"parts": [{"text": prompt}]}]}, timeout=12)
        if res.status_code == 200:
            return res.json()["candidates"][0]["content"]["parts"][0]["text"].strip().replace("\n", " ")
    except Exception:
        pass
    return "رصد ذكي بنسبة سيولة مرتفعة مقارنة بالماركت كاب مع عقد خالٍ من التجميد والمطلعين."

# ==========================================
# 6. المحرك الرئيسي (V6.0)
# ==========================================
def run_hybrid_radar():
    if not acquire_lock():
        print("دورة سابقة قيد التنفيذ حالياً، تم تخطي التداخل.")
        return

    try:
        check_telegram_commands()
        monitor_active_trades()

        history = load_json(HISTORY_FILE, {})
        wallets_db = load_json(WALLETS_FILE, {})
        vip_db = load_json(VIP_WALLETS_FILE, {})

        smart_wallet_hits, vip_wallet_hits = scan_all_smart_wallets(wallets_db, vip_db)
        candidate_cas = set(smart_wallet_hits.keys()) | set(vip_wallet_hits.keys())

        endpoints = [
            "https://api.dexscreener.com/token-profiles/latest/v1",
            "https://api.dexscreener.com/token-boosts/latest/v1",
            "https://api.dexscreener.com/token-boosts/top/v1",
            "https://api.dexscreener.com/latest/dex/search?q=pumpswap",
            "https://api.dexscreener.com/latest/dex/search?q=pump",
            "https://api.dexscreener.com/latest/dex/search?q=raydium"
        ]

        def fetch_ep(url):
            found = []
            try:
                r = requests.get(url, timeout=10)
                if r.status_code == 200:
                    data = r.json()
                    if isinstance(data, list):
                        for item in data:
                            if item.get("chainId") == "solana" and item.get("tokenAddress"):
                                found.append(item["tokenAddress"])
                    elif isinstance(data, dict):
                        for p in (data.get("pairs") or []):
                            if p.get("chainId") == "solana":
                                ca = (p.get("baseToken") or {}).get("address")
                                if ca:
                                    found.append(ca)
            except Exception:
                pass
            return found

        with ThreadPoolExecutor(max_workers=6) as ex:
            for res_list in ex.map(fetch_ep, endpoints):
                candidate_cas.update(res_list)

        ca_list = list(candidate_cas)
        now_ms = time.time() * 1000
        all_valid_pairs = []
        preliminary_gems = []

        for i in range(0, len(ca_list), 25):
            batch = ",".join(ca_list[i:i+25])
            try:
                res = requests.get(f"https://api.dexscreener.com/latest/dex/tokens/{batch}", timeout=12)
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

                    # تجميع العملات الصاعدة لاكتشاف المحافظ الرابحة ومحافظ الـ 100$
                    if change_1h >= 40 and liq >= 10000 and age_hours <= 24:
                        all_valid_pairs.append(pair)

                    if price <= 0 or mc <= 0 or not should_notify(ca, history):
                        continue

                    matched_vips = vip_wallet_hits.get(ca, [])
                    matched_wallets = smart_wallet_hits.get(ca, [])
                    is_vip_pick = len(matched_vips) > 0
                    is_wallet_pick = is_vip_pick or len(matched_wallets) > 0

                    # توازن العمر والسيولة والماركت كاب لالتقاط فرص أكثر بأمان
                    min_age = 5 if is_vip_pick else (10 if is_wallet_pick else 15)
                    max_age_h = 12.0 if is_vip_pick else 8.0
                    if age_mins < min_age or age_hours > max_age_h:
                        continue

                    min_req_liq = 6000 if is_vip_pick else (7500 if is_wallet_pick else MIN_LIQUIDITY)
                    liq_to_mc_ratio = liq / mc
                    min_ratio = 0.08 if is_vip_pick else 0.10
                    max_mc = 700000 if is_vip_pick else (500000 if is_wallet_pick else 400000)

                    if liq < min_req_liq or liq_to_mc_ratio < min_ratio:
                        continue
                    if mc < 20000 or mc > max_mc:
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

                    if not is_vip_pick:
                        if change_5m < -3.0 or change_5m > 55.0 or change_1h < -5.0:
                            continue
                        if total_5m < 8 or total_1h < 25 or vol_5m < 1500:
                            continue
                        if buys_5m < sells_5m * 1.25:
                            continue

                    buy_ratio_5m = round((buys_5m / max(total_5m, 1)) * 100)
                    buy_ratio_1h = round((buys_1h / max(total_1h, 1)) * 100)

                    if not is_vip_pick and (buy_ratio_5m < 55 or buy_ratio_1h < 53):
                        continue

                    base = pair.get("baseToken") or {}
                    liq_bonus = (liq_to_mc_ratio * 200)
                    vip_bonus = len(matched_vips) * 500
                    score = vip_bonus + liq_bonus + (len(matched_wallets) * 180) + (buy_ratio_5m * 1.5) + (vol_5m / 800)

                    preliminary_gems.append({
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
                        "vip_wallets": matched_vips,
                        "smart_wallets": matched_wallets,
                        "score": score
                    })
                except Exception:
                    continue

        preliminary_gems.sort(key=lambda x: x["score"], reverse=True)
        candidates_to_audit = preliminary_gems[:10]
        final_gems = []

        if candidates_to_audit:
            with ThreadPoolExecutor(max_workers=5) as ex:
                future_map = {
                    ex.submit(check_rugcheck_strict, g["ca"], g["age_mins"] < 45 and not g["vip_wallets"]): g
                    for g in candidates_to_audit
                }
                for fut in as_completed(future_map):
                    gem = future_map[fut]
                    is_safe, safety_text = fut.result()
                    if is_safe:
                        gem["safety"] = safety_text
                        final_gems.append(gem)

        updated_wallets, updated_vips = discover_winning_wallets(all_valid_pairs, wallets_db, vip_db)
        save_json(WALLETS_FILE, updated_wallets)
        save_json(VIP_WALLETS_FILE, updated_vips)

        final_gems.sort(key=lambda x: x["score"], reverse=True)
        top_gems = final_gems[:3]

        if not top_gems:
            print(f"تم فحص {len(ca_list)} عملة | VIP: {len(updated_vips)} | رابحة: {len(updated_wallets)}. لا توجد فرص مطابقة حالياً.")
            return

        now_str = now_cairo_str("%d-%m-%Y %H:%M")

        header = (
            f"🎰 <b>رادار الجواهر والمحافظ التاريخية (V6.0) — ({len(top_gems)}) فرص</b>\n"
            f"💼 <b>خطة الـ {PORTFOLIO_TOTAL}$:</b> ادخل بـ <b>{ENTRY_AMOUNT}$</b> | VIP: <b>{len(updated_vips)}</b> | رابحة: <b>{len(updated_wallets)}</b> | <code>{now_str}</code>"
        )
        send_telegram(header)

        for idx, t in enumerate(top_gems, 1):
            ai_note = get_ai_analysis(t)
            p_be = t["price"] * 1.50
            p_2x = t["price"] * 2
            p_5x = t["price"] * 5
            p_20x = t["price"] * 20
            p_sl = t["price"] * 0.80

            dex_url = f"https://dexscreener.com/solana/{t['ca']}"
            rug_url = f"https://rugcheck.xyz/tokens/{t['ca']}"

            if t["vip_wallets"]:
                w_sample = t["vip_wallets"][0]
                w_label = (updated_vips.get(w_sample) or {}).get("label", f"{w_sample[:6]}...{w_sample[-4:]}")
                gmgn_url = f"https://gmgn.ai/sol/address/{w_sample}"
                source_tag = f"👑 <b>صيد محفظة تاريخية (VIP):</b> <a href='{gmgn_url}'>{w_label}</a>"
                strat_name = "VIP_WHALE"
            elif t["smart_wallets"]:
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
                f"  🛡️ <b>تفعيل درع الربح (+50%):</b> عند <code>{fmt_price(p_be)}$</code> (يؤمّن الخروج بـ +8%)\n"
                f"  1️⃣ <b>تأمين رأس المال (2x):</b> بيع 50% عند <code>{fmt_price(p_2x)}$</code> (تسترد الـ {ENTRY_AMOUNT}$ وتكمل مجاناً)\n"
                f"  2️⃣ <b>جني ربح أول (5x):</b> بيع 25% عند <code>{fmt_price(p_5x)}$</code>\n"
                f"  3️⃣ <b>ضربة اليانصيب (20x 🚀):</b> اترك الـ 25% المتبقية من <code>{fmt_price(p_20x)}$</code>\n"
                f"  🛑 <b>وقف الخسارة السريع:</b> <code>{fmt_price(p_sl)}$</code> (-20%)\n"
                f"🔗 <a href='{dex_url}'>الشارت الحي على DexScreener</a> | <a href='{rug_url}'>تقرير RugCheck</a>"
            )
            send_telegram(block)
            time.sleep(0.4)

            history[t["ca"]] = {
                "symbol": t["symbol"],
                "price": t["price"],
                "timestamp": time.time()
            }

        now_ts = time.time()
        cleaned_hist = {k: v for k, v in history.items() if now_ts - v.get("timestamp", 0) < 86400}
        save_json(HISTORY_FILE, cleaned_hist)
    finally:
        release_lock()

if __name__ == "__main__":
    run_hybrid_radar()
