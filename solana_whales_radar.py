import os
import json
import time
import requests
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    from zoneinfo import ZoneInfo
    CAIRO_TZ = ZoneInfo("Africa/Cairo")
except Exception:
    CAIRO_TZ = timezone(timedelta(hours=2))

# ==========================================
# إعدادات المفاتيح والخطة المالية (V9.4 - دقة حساب الأرباح + حماية RPC + تركيز الحيتان)
# ==========================================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
SOLANA_RPC = os.getenv("SOLANA_RPC_URL") or "https://api.mainnet-beta.solana.com"

PORTFOLIO_TOTAL = 100.0    # رأس المال الأساسي 100$
ENTRY_AMOUNT = 10.0        # 10 طلقات × 10$ للطلقة
MAX_OPEN_TRADES = 10       # الحد الأقصى الإجمالي للصفقات المفتوحة
MAX_BALANCED_OPEN = 3      # سقف صفقات الزخم المستقلة (ترك 7 مقاعد لحيتان VIP والمحافظ الذكية)
MIN_LIQUIDITY = 5000       # الحد الأدنى للسيولة لصفقات الحيتان 5,000$
MIN_BALANCED_LIQ = 10000   # الحد الأدنى للسيولة لصفقات الزخم المستقلة 10,000$
MIN_RUGCHECK_LIQ = 3000    # الحد الأدنى للسيولة الحقيقية في RugCheck 3,000$
MAX_DEV_HOLD_PCT = 2.0     # أقصى نسبة مسموح للمطور الاحتفاظ بها (2.0%)
FEE_PCT = 2.0              # خصم تقديري 2% لرسوم الشبكة والمنصة

HISTORY_FILE = "sent_tokens.json"
WALLETS_FILE = "smart_wallets.json"
VIP_WALLETS_FILE = "vip_wallets.json"
TRADES_FILE = "my_trades.json"
STATS_FILE = "stats.json"
LOCK_FILE = "radar.lock"
COOLDOWN_SECONDS = 21600   # منع تكرار إرسال نفس العملة لمدة 6 ساعات
AUTO_RESET_TAG = "v9.4_precision_fix"

SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
IGNORED_MINTS = {SOL_MINT, USDC_MINT, USDT_MINT}

_LOCK_FD = None
_SOL_PRICE_CACHE = {"price": 150.0, "ts": 0.0}
_RPC_429_COUNT = 0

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
    global _LOCK_FD
    if fcntl is not None:
        try:
            _LOCK_FD = open(LOCK_FILE, "w")
            fcntl.flock(_LOCK_FD.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            _LOCK_FD.write(str(os.getpid()))
            _LOCK_FD.flush()
            return True
        except Exception:
            if _LOCK_FD is not None:
                try:
                    _LOCK_FD.close()
                except Exception:
                    pass
                _LOCK_FD = None
            return False

    if os.path.exists(LOCK_FILE):
        try:
            if time.time() - os.path.getmtime(LOCK_FILE) < 300:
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
    global _LOCK_FD
    if fcntl is not None and _LOCK_FD is not None:
        try:
            fcntl.flock(_LOCK_FD.fileno(), fcntl.LOCK_UN)
            _LOCK_FD.close()
        except Exception:
            pass
        _LOCK_FD = None
    try:
        if os.path.exists(LOCK_FILE):
            os.remove(LOCK_FILE)
    except Exception:
        pass

def get_sol_usd_price():
    now_ts = time.time()
    if now_ts - _SOL_PRICE_CACHE["ts"] < 300 and _SOL_PRICE_CACHE["price"] > 0:
        return _SOL_PRICE_CACHE["price"]
    try:
        res = requests.get(f"https://api.dexscreener.com/latest/dex/tokens/{SOL_MINT}", timeout=8)
        if res.status_code == 200:
            pairs = [p for p in (res.json().get("pairs") or []) if p.get("chainId") == "solana"]
            if pairs:
                best = max(pairs, key=lambda p: float((p.get("liquidity") or {}).get("usd", 0)))
                price = float(best.get("priceUsd") or 0)
                if price > 0:
                    _SOL_PRICE_CACHE["price"] = price
                    _SOL_PRICE_CACHE["ts"] = now_ts
                    return price
    except Exception:
        pass
    return _SOL_PRICE_CACHE["price"]

def should_notify(ca, history):
    if ca not in history:
        return True
    elapsed = time.time() - history[ca].get("timestamp", 0)
    return elapsed >= COOLDOWN_SECONDS

def send_telegram(text):
    if not TELEGRAM_TOKEN or not CHAT_ID:
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for attempt in range(2):
        try:
            res = requests.post(url, json={
                "chat_id": CHAT_ID,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True
            }, timeout=12)
            if res.status_code == 200:
                return True
            time.sleep(1.0)
        except Exception:
            if attempt == 0:
                time.sleep(1.0)
    return False

def calculate_dynamic_targets(mc, liq, buy_ratio_5m=60, is_vip=False):
    if is_vip or mc < 60000:
        return {
            "profile": "عملة صغيرة / صيد حوت (أهداف طموحة)",
            "be_mult": 1.32,
            "be_exit": 1.15,
            "t1_mult": 1.90,
            "t2_mult": 5.50,
            "t3_mult": 25.00,
            "sl_mult": 0.64   # وقف خسارة مرن -36% (-3.60$)
        }
    elif mc <= 180000:
        return {
            "profile": "عملة متوسطة (أهداف متوازنة)",
            "be_mult": 1.28,
            "be_exit": 1.14,
            "t1_mult": 1.75,
            "t2_mult": 4.20,
            "t3_mult": 15.00,
            "sl_mult": 0.70   # وقف خسارة مرن -30% (-3.00$)
        }
    else:
        return {
            "profile": "عملة كبيرة (جني سريع وحماية مشددة)",
            "be_mult": 1.25,
            "be_exit": 1.12,
            "t1_mult": 1.60,
            "t2_mult": 3.20,
            "t3_mult": 8.00,
            "sl_mult": 0.75   # وقف خسارة مرن -25% (-2.50$)
        }

def auto_reset_old_records_once():
    stats = load_json(STATS_FILE, {})
    if stats.get("reset_version") == AUTO_RESET_TAG:
        return
    last_uid = stats.get("last_update_id", 0)
    clean_stats = {
        "reset_version": AUTO_RESET_TAG,
        "last_update_id": last_uid,
        "starting_capital": PORTFOLIO_TOTAL,
        "closed_trades": []
    }
    save_json(STATS_FILE, clean_stats)
    save_json(TRADES_FILE, [])
    save_json(HISTORY_FILE, {})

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
                    mc = float(p.get("marketCap") or p.get("fdv") or 0)
                    if ca not in result_map or liq > result_map[ca]["liq"]:
                        result_map[ca] = {
                            "price": float(p.get("priceUsd") or 0),
                            "symbol": (p.get("baseToken") or {}).get("symbol", "TOKEN"),
                            "dex": p.get("dexId", "PUMPSWAP").upper(),
                            "liq": liq,
                            "mc": mc
                        }
        except Exception:
            continue
    return result_map

def get_token_live_info(ca):
    info = get_tokens_batch_info([ca]).get(ca)
    if info:
        return info["price"], info["symbol"], info["dex"], info["mc"], info["liq"]
    return 0.0, "TOKEN", "PUMPSWAP", 50000.0, 10000.0

# ==========================================
# 2. نظام الإحصائيات بالدولار ($) + المحافظ التاريخية VIP + أوامر تليجرام
# ==========================================
def init_stats():
    return {
        "reset_version": AUTO_RESET_TAG,
        "last_update_id": 0,
        "starting_capital": PORTFOLIO_TOTAL,
        "closed_trades": []
    }

def auto_open_trade(ca, symbol, dex, entry_price, strategy, targets, source_wallets=None):
    trades = load_json(TRADES_FILE, [])
    open_trades = [t for t in trades if t.get("status") == "open"]

    for t in open_trades:
        if t.get("ca") == ca:
            return False, "مفتوحة مسبقاً"

    if len(open_trades) >= MAX_OPEN_TRADES:
        return False, "بلغت الحد الأقصى (10 صفقات)"

    if strategy == "BALANCED_GEM":
        balanced_open = [t for t in open_trades if t.get("strategy") == "BALANCED_GEM"]
        if len(balanced_open) >= MAX_BALANCED_OPEN:
            return False, f"اكتمل سقف صفقات الزخم ({MAX_BALANCED_OPEN}/{MAX_BALANCED_OPEN}) — المقاعد المتبقية محجوزة لحيتان VIP"

    trades.append({
        "ca": ca,
        "symbol": symbol,
        "dex": dex,
        "strategy": strategy,
        "entry_price": entry_price,
        "invested_usd": ENTRY_AMOUNT,
        "remaining_usd": ENTRY_AMOUNT,
        "targets": targets,
        "source_wallets": source_wallets or [],
        "status": "open",
        "source": "auto_radar",
        "alerted": [],
        "opened_at": now_cairo_str()
    })
    save_json(TRADES_FILE, trades)
    return True, "مراقبة تلقائية مفعّلة 📡"

def update_vip_reputation(source_wallets, is_win):
    if not source_wallets:
        return
    vip_db = load_json(VIP_WALLETS_FILE, {})
    wallets_db = load_json(WALLETS_FILE, {})
    now_ts = time.time()
    changed_vip = False
    changed_w = False

    for w in source_wallets:
        if w in vip_db and not vip_db[w].get("banned"):
            if is_win:
                vip_db[w]["wins"] = vip_db[w].get("wins", 1) + 1
                vip_db[w]["consecutive_losses"] = 0
                vip_db[w]["last_active"] = now_ts
                changed_vip = True
            else:
                losses = vip_db[w].get("consecutive_losses", 0) + 1
                vip_db[w]["consecutive_losses"] = losses
                if losses >= 2:
                    vip_db[w]["banned"] = True
                    vip_db[w]["banned_until"] = now_ts + (14 * 86400)
                changed_vip = True

        if w in wallets_db and not is_win:
            wallets_db.pop(w, None)
            changed_w = True

    if changed_vip:
        save_json(VIP_WALLETS_FILE, vip_db)
    if changed_w:
        save_json(WALLETS_FILE, wallets_db)

def record_closed_trade(
    symbol, dex, strategy, entry_price, exit_price,
    sold_usd=ENTRY_AMOUNT, is_partial=False, source_wallets=None
):
    stats = load_json(STATS_FILE, init_stats())
    raw_pct = ((exit_price - entry_price) / entry_price) * 100.0
    net_pct = round(raw_pct - FEE_PCT, 2)
    net_usd = round((sold_usd * net_pct) / 100.0, 2)

    if net_usd > 0.30:
        outcome = "win"
        update_vip_reputation(source_wallets, is_win=True)
    elif net_usd >= -0.30:
        outcome = "breakeven"
    else:
        outcome = "loss"
        if not is_partial:
            update_vip_reputation(source_wallets, is_win=False)

    stats.setdefault("closed_trades", []).append({
        "symbol": symbol,
        "dex": dex,
        "strategy": strategy,
        "entry": entry_price,
        "exit": exit_price,
        "invested_usd": sold_usd,
        "net_usd": net_usd,
        "net_pct": net_pct,
        "outcome": outcome,
        "is_partial": is_partial,
        "closed_at": now_cairo_str()
    })
    save_json(STATS_FILE, stats)
    return net_usd

def build_help_report():
    return (
        "🤖 <b>دليل أوامر رادار Solana Sniper V9.4:</b>\n\n"
        "• <code>/stats</code> — التقرير المالي التراكمي وأداء الاستراتيجيات\n"
        "• <code>/trades</code> — متابعة الصفقات المفتوحة والأرباح العائمة\n"
        "• <code>/vips</code> — قائمة حيتان النخبة النشطة والمحافظ المرشحة\n"
        "• <code>/buy عقد_العملة السعر المبلغ</code> — تسجيل صفقة يدوياً\n"
        "• <code>/sell رمز_العملة</code> — إغلاق صفقة مفتوحة يدوياً\n"
        "• <code>/add_vip عنوان_المحفظة الاسم</code> — إضافة حوت VIP يدوياً\n"
        "• <code>/del_vip عنوان_المحفظة</code> — حذف محفظة VIP\n"
        "• <code>/reset</code> — تصفير الرصيد والإحصائيات والبدء من 100$"
    )

def build_open_trades_report():
    trades = load_json(TRADES_FILE, [])
    open_trades = [t for t in trades if t.get("status") == "open"]

    if not open_trades:
        return "📭 <b>لا توجد صفقات مفتوحة حالياً.</b>\nسيتم فتح الصفقات تلقائياً مع أول جوهرة يرصدها الرادار، أو يمكنك إضافتها بأمر:\n<code>/buy عقد_العملة سعر_الدخول</code>"

    live_map = get_tokens_batch_info([t.get("ca", "") for t in open_trades])
    lines = [f"📡 <b>الصفقات المفتوحة قيد المراقبة ({len(open_trades)}/{MAX_OPEN_TRADES}):</b>\n"]

    for idx, t in enumerate(open_trades, 1):
        ca = t.get("ca", "")
        symbol = t.get("symbol", "TOKEN")
        entry = float(t.get("entry_price") or 0)
        rem_usd = float(t.get("remaining_usd") or t.get("invested_usd") or ENTRY_AMOUNT)
        tg = t.get("targets") or {"t1_mult": 1.8, "t2_mult": 4.5, "t3_mult": 15.0}
        curr = (live_map.get(ca) or {}).get("price", 0)

        if curr > 0 and entry > 0:
            pct = ((curr - entry) / entry) * 100
            pnl_usd = (rem_usd * pct) / 100.0
            status_icon = "🟢" if pnl_usd >= 0 else "🔴"
            tags = " | ".join(t.get("alerted", []))
            tag_str = f" [{tags}]" if tags else ""
            lines.append(
                f"{idx}) {status_icon} <b>{symbol}</b> (متبقي {rem_usd:.2f}$): دخول <code>{fmt_price(entry)}$</code> ⬅️ الآن <code>{fmt_price(curr)}$</code> (<b>{pnl_usd:+.2f}$</b>) | أهداف: {tg['t1_mult']}x/{tg['t2_mult']}x/{tg['t3_mult']}x{tag_str}"
            )
        else:
            lines.append(f"{idx}) ⏳ <b>{symbol}</b> (متبقي {rem_usd:.2f}$): دخول <code>{fmt_price(entry)}$</code>")

    lines.append("\n💡 لإغلاق أي صفقة يدوياً اكتب: <code>/sell رمز_العملة</code>")
    return "\n".join(lines)

def build_stats_report():
    stats = load_json(STATS_FILE, init_stats())
    closed = stats.get("closed_trades", [])
    start_cap = float(stats.get("starting_capital", PORTFOLIO_TOTAL))
    trades = load_json(TRADES_FILE, [])
    open_trades = [t for t in trades if t.get("status") == "open"]
    open_count = len(open_trades)
    allocated_usd = round(sum(float(t.get("remaining_usd") or t.get("invested_usd") or ENTRY_AMOUNT) for t in open_trades), 2)

    if not closed:
        return (
            "📊 <b>التقرير المالي التراكمي بالدولار ($) — Solana Sniper V9.4</b>\n\n"
            f"• رأس المال الأساسي: <b>{start_cap:.2f}$</b>\n"
            f"• الرصيد التراكمي الحالي: <b>{start_cap:.2f}$</b> (<b>+0.00$</b>)\n"
            f"• الصفقات المفتوحة حالياً: <b>{open_count}/{MAX_OPEN_TRADES}</b> (مستثمر: <b>{allocated_usd:.0f}$</b>) | المغلقة: <b>0</b>\n\n"
            "💡 أرسل <code>/trades</code> لمتابعة الصفقات المفتوحة، أو <code>/vips</code> لرؤية حيتان النخبة."
        )

    total = len(closed)
    wins = [t for t in closed if t["outcome"] == "win"]
    losses = [t for t in closed if t["outcome"] == "loss"]
    breakevens = [t for t in closed if t["outcome"] == "breakeven"]

    def get_usd(t):
        if "net_usd" in t:
            return float(t["net_usd"])
        inv = float(t.get("invested_usd") or ENTRY_AMOUNT)
        return round((inv * float(t.get("net_pct", 0))) / 100.0, 2)

    total_net_usd = round(sum(get_usd(t) for t in closed), 2)
    current_balance = round(start_cap + total_net_usd, 2)
    avg_win_usd = round(sum(get_usd(t) for t in wins) / len(wins), 2) if wins else 0.0
    avg_loss_usd = round(sum(get_usd(t) for t in losses) / len(losses), 2) if losses else 0.0

    dex_map = {}
    for t in closed:
        d = t.get("dex", "PUMPSWAP")
        dex_map.setdefault(d, []).append(t)

    dex_lines = []
    for d, d_trades in dex_map.items():
        dw = len([x for x in d_trades if x["outcome"] == "win"])
        dl = len([x for x in d_trades if x["outcome"] == "loss"])
        d_usd = round(sum(get_usd(x) for x in d_trades), 2)
        dex_lines.append(f"• {d}: {dw} ربح / {dl} خسارة | صافي: <b>{d_usd:+.2f}$</b>")

    strat_map = {}
    for t in closed:
        s = t.get("strategy", "BALANCED_GEM")
        strat_map.setdefault(s, []).append(t)

    strat_lines = []
    for s, s_trades in strat_map.items():
        sw = len([x for x in s_trades if x["outcome"] == "win"])
        sl = len([x for x in s_trades if x["outcome"] == "loss"])
        s_usd = round(sum(get_usd(x) for x in s_trades), 2)
        strat_lines.append(f"• {s}: {sw}W/{sl}L | صافي: <b>{s_usd:+.2f}$</b>")

    bal_icon = "📈" if total_net_usd >= 0 else "📉"

    return (
        f"📊 <b>التقرير المالي التراكمي بالدولار ($) — Solana Sniper V9.4</b>\n\n"
        f"• رأس المال الأساسي: <b>{start_cap:.2f}$</b>\n"
        f"• {bal_icon} <b>الرصيد التراكمي الحالي: {current_balance:.2f}$</b> (صافي الربح/الخسارة: <b>{total_net_usd:+.2f}$</b>)\n"
        f"• إجمالي العمليات المسجلة: <b>{total}</b> (ربح: <b>{len(wins)}</b> ✅ | خسارة: <b>{len(losses)}</b> 🔴 | تعادل: <b>{len(breakevens)}</b> 🔒)\n"
        f"• متوسط الربح: <b>{avg_win_usd:+.2f}$</b> | متوسط الخسارة: <b>{avg_loss_usd:+.2f}$</b>\n"
        f"• صفقات مفتوحة حالياً: <b>{open_count}/{MAX_OPEN_TRADES}</b> ⏳\n\n"
        f"🏛️ <b>الأداء حسب المنصة:</b>\n" + "\n".join(dex_lines) + "\n\n"
        f"🎯 <b>الأداء حسب الاستراتيجية:</b>\n" + "\n".join(strat_lines)
    )

def handle_reset_command():
    stats = load_json(STATS_FILE, init_stats())
    last_uid = stats.get("last_update_id", 0)
    save_json(STATS_FILE, {
        "reset_version": AUTO_RESET_TAG,
        "last_update_id": last_uid,
        "starting_capital": PORTFOLIO_TOTAL,
        "closed_trades": []
    })
    save_json(TRADES_FILE, [])
    save_json(HISTORY_FILE, {})
    send_telegram(
        f"🧹 <b>تم تصفير الحساب والإحصائيات بنجاح!</b>\n"
        f"• رأس المال الحالي: <b>{PORTFOLIO_TOTAL:.2f}$</b> | صافي الربح/الخسارة: <b>0.00$</b>"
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
        "wins": 3,
        "roi_pct": 1000.0,
        "max_hit_pct": 1000.0,
        "manual": True,
        "consecutive_losses": 0,
        "last_active": time.time(),
        "banned": False,
        "added_at": now_cairo_str()
    }
    save_json(VIP_WALLETS_FILE, vips)
    active_count = len([v for v in vips.values() if not v.get("banned")])
    send_telegram(
        f"👑 <b>تمت إضافة المحفظة لقائمة النخبة النشطة!</b>\n"
        f"• الاسم: <b>{label}</b>\n"
        f"• العنوان: <code>{addr}</code>\n"
        f"• إجمالي محافظ النخبة النشطة: <b>{active_count}</b>"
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
        send_telegram(f"🗑️ تم حذف المحفظة <b>{removed.get('label', addr[:6])}</b> نهائياً.")
    else:
        send_telegram("❌ هذه المحفظة غير موجودة في قائمة VIP.")

def handle_clear_vips_command():
    save_json(VIP_WALLETS_FILE, {})
    send_telegram("🧹 <b>تم مسح قائمة VIP بالكامل!</b>")

def build_vips_report():
    vips = load_json(VIP_WALLETS_FILE, {})
    wallets = load_json(WALLETS_FILE, {})
    active_vips = {k: v for k, v in vips.items() if not v.get("banned")}
    banned_count = len(vips) - len(active_vips)

    if not active_vips and not wallets:
        return "👑 <b>محرك V9.4 يجمع الآن الحيتان من العملات الصاعدة...</b>"
    lines = [f"👑 <b>حيتان النخبة — V9.4 (VIP: {len(active_vips)} | مطرودة: {banned_count} | قيد المتابعة: {len(wallets)}):</b>\n"]
    sorted_vips = sorted(active_vips.items(), key=lambda x: x[1].get("roi_pct", 0), reverse=True)
    for idx, (addr, info) in enumerate(sorted_vips[:15], 1):
        label = info.get("label", "Whale")
        roi = info.get("roi_pct", 0)
        wins = info.get("wins", 1)
        gmgn_url = f"https://gmgn.ai/sol/address/{addr}"
        roi_str = f"عائد +{roi:,.0f}%" if roi > 0 else f"{wins} عملات رابحة"
        lines.append(f"{idx}) <b>{label}</b> [{roi_str}]: <a href='{gmgn_url}'>{addr[:6]}...{addr[-4:]}</a>")
    return "\n".join(lines)

def handle_buy_command(parts):
    if len(parts) < 2:
        send_telegram("⚠️ الصيغة الصحيحة:\n<code>/buy عقد_العملة سعر_الدخول مبلغ_الدخول_بالدولار</code>")
        return
    ca = parts[1].strip()
    live_price, symbol, dex, mc, liq = get_token_live_info(ca)
    try:
        entry_price = float(parts[2]) if len(parts) >= 3 else live_price
        inv_usd = float(parts[3]) if len(parts) >= 4 else ENTRY_AMOUNT
    except ValueError:
        send_telegram("❌ تأكد من إدخال أرقام صحيحة لسعر الدخول ومبلغ الدخول.")
        return

    if entry_price <= 0 or inv_usd <= 0:
        send_telegram("❌ تعذر تسجيل الصفقة: تأكد من صحة عقد العملة (CA) وأن السعر والمبلغ أكبر من صفر.")
        return

    targets = calculate_dynamic_targets(mc, liq)
    trades = load_json(TRADES_FILE, [])
    updated = False
    for t in trades:
        if t.get("ca") == ca and t.get("status") == "open":
            t["entry_price"] = entry_price
            t["invested_usd"] = inv_usd
            t["remaining_usd"] = inv_usd
            t["targets"] = targets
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
            "invested_usd": inv_usd,
            "remaining_usd": inv_usd,
            "targets": targets,
            "source_wallets": [],
            "status": "open",
            "source": "manual_user",
            "alerted": [],
            "opened_at": now_cairo_str()
        })
    save_json(TRADES_FILE, trades)
    send_telegram(
        f"✅ <b>تم تسجيل صفقة {symbol} ({dex}) بنجاح!</b>\n"
        f"• مبلغ الدخول: <b>{inv_usd:.2f}$</b> | السعر: <code>{fmt_price(entry_price)}$</code>\n"
        f"• الأهداف المحددة تلقائياً للعملة: <b>{targets['t1_mult']}x</b> / <b>{targets['t2_mult']}x</b> / <b>{targets['t3_mult']}x</b>"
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
            rem_usd = float(t.get("remaining_usd") or t.get("invested_usd") or ENTRY_AMOUNT)
            symbol = t.get("symbol", "TOKEN")
            dex = t.get("dex", "PUMPSWAP")
            strategy = t.get("strategy", "BALANCED_GEM")
            src_w = t.get("source_wallets", [])
            curr, _, _, _, _ = get_token_live_info(ca)
            if curr <= 0:
                curr = entry
            net_usd = record_closed_trade(
                symbol, dex, strategy, entry, curr,
                sold_usd=rem_usd, is_partial=False, source_wallets=src_w
            )
            t["status"] = "closed"
            t["remaining_usd"] = 0.0
            closed_any = True
            send_telegram(
                f"🏁 <b>تم إغلاق صفقة {symbol} يدوياً وتسجيلها في الحساب!</b>\n"
                f"• الدخول: <code>{fmt_price(entry)}$</code> ⬅️ الخروج: <code>{fmt_price(curr)}$</code>\n"
                f"• صافي الربح/الخسارة للجزء المباع ({rem_usd:.2f}$): <b>{net_usd:+.2f}$</b>"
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
        res = requests.get(url, params={"offset": last_id + 1, "timeout": 2}, timeout=8)
        if res.status_code == 200:
            updates = res.json().get("result") or []
            if not updates:
                return
            max_id = max(u.get("update_id", 0) for u in updates)

            processed_cmds = set()
            for u in updates:
                try:
                    msg = u.get("message") or {}
                    chat_id_str = str((msg.get("chat") or {}).get("id", ""))
                    raw_text = (msg.get("text") or "").strip()

                    if chat_id_str != str(CHAT_ID) or not raw_text:
                        continue

                    parts = raw_text.split()
                    cmd = parts[0].lower()

                    if cmd in ["/start", "/help", "help", "مساعدة", "الاوامر"] and "help" not in processed_cmds:
                        send_telegram(build_help_report())
                        processed_cmds.add("help")
                    elif cmd in ["/reset", "reset", "تصفير", "فرمتة"] and "reset" not in processed_cmds:
                        handle_reset_command()
                        processed_cmds.add("reset")
                    elif cmd in ["/stats", "stats", "احصائيات", "تقرير"] and "stats" not in processed_cmds:
                        send_telegram(build_stats_report())
                        processed_cmds.add("stats")
                    elif cmd in ["/trades", "trades", "صفقاتي", "الصفقات"] and "trades" not in processed_cmds:
                        send_telegram(build_open_trades_report())
                        processed_cmds.add("trades")
                    elif cmd in ["/buy", "buy", "شراء"]:
                        handle_buy_command(parts)
                    elif cmd in ["/sell", "sell", "بيع"]:
                        handle_sell_command(parts)
                    elif cmd in ["/add_vip", "add_vip", "اضافة_محفظة"]:
                        handle_add_vip_command(parts)
                    elif cmd in ["/del_vip", "del_vip", "حذف_محفظة"]:
                        handle_del_vip_command(parts)
                    elif cmd in ["/clear_vips", "clear_vips", "مسح_المحافظ"] and "clear_vips" not in processed_cmds:
                        handle_clear_vips_command()
                        processed_cmds.add("clear_vips")
                    elif cmd in ["/vips", "vips", "المحافظ", "/status"] and "vips" not in processed_cmds:
                        send_telegram(build_vips_report())
                        processed_cmds.add("vips")
                except Exception:
                    continue

            if max_id > last_id:
                latest_stats = load_json(STATS_FILE, init_stats())
                latest_stats["last_update_id"] = max_id
                save_json(STATS_FILE, latest_stats)
                requests.get(url, params={"offset": max_id + 1, "timeout": 1}, timeout=5)
    except Exception:
        pass

# ==========================================
# 3. مراقب الصفقات الديناميكي (حساب دقيق للأرباح الجزئية + درع حماية مبكر + وقف خسارة مرن)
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
        rem_usd = float(trade.get("remaining_usd") if "remaining_usd" in trade else trade.get("invested_usd") or ENTRY_AMOUNT)
        tg = trade.get("targets") or {"be_mult": 1.28, "be_exit": 1.14, "t1_mult": 1.75, "t2_mult": 4.20, "t3_mult": 15.0, "sl_mult": 0.70}
        symbol = trade.get("symbol", "TOKEN")
        dex = trade.get("dex", "PUMPSWAP")
        strategy = trade.get("strategy", "BALANCED_GEM")
        src_w = trade.get("source_wallets", [])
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
            pnl_usd = (rem_usd * (mult - 1))
            dex_url = f"https://dexscreener.com/solana/{ca}"
            be_active = "be_armed" in alerted

            be_m = float(tg.get("be_mult", 1.28))
            be_exit_m = float(tg.get("be_exit", 1.14))
            t1_m = float(tg.get("t1_mult", 1.75))
            t2_m = float(tg.get("t2_mult", 4.20))
            t3_m = float(tg.get("t3_mult", 15.0))
            sl_m = float(tg.get("sl_mult", 0.70))

            if mult >= t3_m and "t3" not in alerted:
                net_usd = record_closed_trade(
                    f"{symbol} (الهدف 3)", dex, strategy, entry_price, curr_price,
                    sold_usd=rem_usd, is_partial=False, source_wallets=src_w
                )
                alerts.append(
                    f"💎 <b>الهدف الثالث الأقصى ({t3_m}x) تحقق! — {symbol} ({dex})</b>\n"
                    f"• دخولك: <code>{fmt_price(entry_price)}$</code> ⬅️ الآن: <code>{fmt_price(curr_price)}$</code>\n"
                    f"• <b>صافي الربح المسجل للجزء المتبقي:</b> <b>{net_usd:+.2f}$</b> 🚀\n"
                    f"🔗 <a href='{dex_url}'>افتح الشارت للبيع فوراً</a>"
                )
                alerted.extend(["t1", "t2", "t3"])
                trade["remaining_usd"] = 0.0
                trade["status"] = "closed"
                state_changed = True

            elif mult >= t2_m and "t2" not in alerted:
                sold_part = round(rem_usd * 0.50, 2)
                net_usd = record_closed_trade(
                    f"{symbol} (الهدف 2)", dex, strategy, entry_price, curr_price,
                    sold_usd=sold_part, is_partial=True, source_wallets=src_w
                )
                trade["remaining_usd"] = round(rem_usd - sold_part, 2)
                alerts.append(
                    f"🚀 <b>الهدف الثاني ({t2_m}x) تحقق! — {symbol} ({dex})</b>\n"
                    f"• تم بيع نصف المتبقي وتسجيل ربح فوري: <b>{net_usd:+.2f}$</b> في حسابك!\n"
                    f"• المتبقي في الصفقة: <b>{trade['remaining_usd']:.2f}$</b> للهدف الثالث (<b>{t3_m}x</b>)\n"
                    f"🔗 <a href='{dex_url}'>افتح الشارت للبيع</a>"
                )
                alerted.extend(["t1", "t2"])
                state_changed = True

            elif mult >= t1_m and "t1" not in alerted:
                sold_part = round(rem_usd * 0.50, 2)
                net_usd = record_closed_trade(
                    f"{symbol} (الهدف 1)", dex, strategy, entry_price, curr_price,
                    sold_usd=sold_part, is_partial=True, source_wallets=src_w
                )
                trade["remaining_usd"] = round(rem_usd - sold_part, 2)
                alerts.append(
                    f"🎯 <b>مبروك! الهدف الأول ({t1_m}x) تحقق! — {symbol} ({dex})</b>\n"
                    f"• تم بيع 50% وتسجيل ربح فوري: <b>{net_usd:+.2f}$</b> في حسابك!\n"
                    f"• المتبقي في الصفقة: <b>{trade['remaining_usd']:.2f}$</b> يكمل مجاناً!\n"
                    f"🔗 <a href='{dex_url}'>افتح الشارت للبيع</a>"
                )
                alerted.append("t1")
                state_changed = True

            elif mult >= be_m and "be_armed" not in alerted and "t1" not in alerted:
                alerts.append(
                    f"🛡️ <b>تم تفعيل درع حماية الربح ({be_m}x) — {symbol} ({dex})</b>\n"
                    f"• الربح العائم الآن: <b>{pnl_usd:+.2f}$</b> عند سعر <code>{fmt_price(curr_price)}$</code>\n"
                    f"• <b>القرار:</b> تم تأمين الصفقة؛ أي ارتداد لـ <b>{be_exit_m}x</b> يغلقها بربح مضمون."
                )
                alerted.append("be_armed")
                state_changed = True

            elif mult <= sl_m and "sl" not in alerted:
                net_usd = record_closed_trade(
                    symbol, dex, strategy, entry_price, curr_price,
                    sold_usd=rem_usd, is_partial=False, source_wallets=src_w
                )
                if "t1" in alerted:
                    alerts.append(
                        f"🔒 <b>إغلاق متبقي صفقة {symbol} ({dex}) بعد جني أرباح سابقة</b>\n"
                        f"• نتيجة الجزء المتبقي: <b>{net_usd:+.2f}$</b>"
                    )
                else:
                    alerts.append(
                        f"🛑 <b>تنبيه وقف الخسارة — {symbol} ({dex})</b>\n"
                        f"• دخولك: <code>{fmt_price(entry_price)}$</code> ⬅️ الآن: <code>{fmt_price(curr_price)}$</code>\n"
                        f"• <b>الخسارة المسجلة:</b> <b>{net_usd:+.2f}$</b>\n"
                        f"🔗 <a href='{dex_url}'>افتح الشارت</a>"
                    )
                alerted.append("sl")
                trade["remaining_usd"] = 0.0
                trade["status"] = "closed"
                state_changed = True

            elif be_active and "t1" not in alerted and mult <= be_exit_m and "sl" not in alerted:
                net_usd = record_closed_trade(
                    symbol, dex, strategy, entry_price, curr_price,
                    sold_usd=rem_usd, is_partial=False, source_wallets=src_w
                )
                be_title = "إغلاق مؤمّن بربح" if net_usd > 0 else "إغلاق عند ارتداد درع الحماية"
                alerts.append(
                    f"🔒 <b>{be_title} — {symbol} ({dex})</b>\n"
                    f"• ارتد السعر لـ <code>{fmt_price(curr_price)}$</code>، النتيجة المسجلة: <b>{net_usd:+.2f}$</b>"
                )
                alerted.append("sl")
                trade["remaining_usd"] = 0.0
                trade["status"] = "closed"
                state_changed = True

            trade["alerted"] = list(dict.fromkeys(alerted))

        updated_trades.append(trade)

    if state_changed:
        save_json(TRADES_FILE, updated_trades)
    if alerts:
        send_telegram("🔔 <b>تنبيه عاجل من مراقب صفقاتك:</b>\n\n" + "\n\n".join(alerts))

# ==========================================
# 4. محرك الحيتان الذكي (V9.4 - حماية RPC + تدقيق سريع + طرد الخاسرين)
# ==========================================
def rpc_single_call(method, params, timeout=9):
    global _RPC_429_COUNT
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    for attempt in range(2):
        try:
            res = requests.post(SOLANA_RPC, json=payload, timeout=timeout)
            if res.status_code == 200:
                return res.json()
            elif res.status_code == 429:
                _RPC_429_COUNT += 1
                time.sleep(2.0 * (attempt + 1))
                continue
        except Exception:
            if attempt == 0:
                time.sleep(1.0)
    return {}

def rpc_batch_transactions(signatures, limit=12):
    global _RPC_429_COUNT
    if not signatures:
        return []
    batch_payload = [
        {
            "jsonrpc": "2.0", "id": i,
            "method": "getTransaction",
            "params": [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}]
        }
        for i, sig in enumerate(signatures[:limit])
    ]
    for attempt in range(2):
        try:
            res = requests.post(SOLANA_RPC, json=batch_payload, timeout=14)
            if res.status_code == 200 and isinstance(res.json(), list):
                return [item.get("result") for item in res.json() if item.get("result")]
            elif res.status_code == 429:
                _RPC_429_COUNT += 1
                time.sleep(2.0 * (attempt + 1))
                continue
        except Exception:
            if attempt == 0:
                time.sleep(1.0)
    return []

def get_wallet_effective_sol_delta(wallet, meta, account_keys, sol_usd_price=150.0):
    pre_sol = meta.get("preBalances") or []
    post_sol = meta.get("postBalances") or []
    pre_tb = meta.get("preTokenBalances") or []
    post_tb = meta.get("postTokenBalances") or []

    native_delta = 0.0
    if wallet in account_keys:
        idx_w = account_keys.index(wallet)
        if idx_w < len(pre_sol) and idx_w < len(post_sol):
            native_delta = (post_sol[idx_w] - pre_sol[idx_w]) / 1e9

    wsol_pre = sum(float((tb.get("uiTokenAmount") or {}).get("uiAmount") or 0)
                   for tb in pre_tb if tb.get("owner") == wallet and tb.get("mint") == SOL_MINT)
    wsol_post = sum(float((tb.get("uiTokenAmount") or {}).get("uiAmount") or 0)
                    for tb in post_tb if tb.get("owner") == wallet and tb.get("mint") == SOL_MINT)
    wsol_delta = wsol_post - wsol_pre

    stable_pre = sum(float((tb.get("uiTokenAmount") or {}).get("uiAmount") or 0)
                     for tb in pre_tb if tb.get("owner") == wallet and tb.get("mint") in {USDC_MINT, USDT_MINT})
    stable_post = sum(float((tb.get("uiTokenAmount") or {}).get("uiAmount") or 0)
                      for tb in post_tb if tb.get("owner") == wallet and tb.get("mint") in {USDC_MINT, USDT_MINT})
    safe_sol_price = sol_usd_price if sol_usd_price > 0 else 150.0
    stable_in_sol = (stable_post - stable_pre) / safe_sol_price

    return native_delta + wsol_delta + stable_in_sol

def audit_wallet_realized_pnl(wallet):
    try:
        sol_price = get_sol_usd_price()
        res = rpc_single_call("getSignaturesForAddress", [wallet, {"limit": 40}], timeout=9)
        raw_sigs = res.get("result") or []

        recent_5m = [s for s in raw_sigs if (time.time() - (s.get("blockTime") or 0) <= 300)]
        if len(recent_5m) >= 12:
            return "loss", -100.0, 0.0, 0

        valid_sigs = [s["signature"] for s in raw_sigs if not s.get("err")][:20]
        if len(valid_sigs) < 3:
            return "inconclusive", 0.0, 0.0, 0

        tx_results = []
        for i in range(0, len(valid_sigs), 10):
            tx_results.extend(rpc_batch_transactions(valid_sigs[i:i+10], limit=10))
            if i + 10 < len(valid_sigs):
                time.sleep(0.30)

        if not tx_results:
            return "inconclusive", 0.0, 0.0, 0

        token_buys = {}
        token_sells = {}

        for result in tx_results:
            meta = result.get("meta") or {}
            pre_tb = meta.get("preTokenBalances") or []
            post_tb = meta.get("postTokenBalances") or []
            raw_keys = (result.get("transaction") or {}).get("message", {}).get("accountKeys", [])
            account_keys = [k.get("pubkey") if isinstance(k, dict) else k for k in raw_keys]

            eff_delta = get_wallet_effective_sol_delta(wallet, meta, account_keys, sol_price)

            pre_map = {tb.get("mint"): float((tb.get("uiTokenAmount") or {}).get("uiAmount") or 0)
                       for tb in pre_tb if tb.get("owner") == wallet}
            post_map = {tb.get("mint"): float((tb.get("uiTokenAmount") or {}).get("uiAmount") or 0)
                        for tb in post_tb if tb.get("owner") == wallet}

            all_mints = (set(pre_map.keys()) | set(post_map.keys())) - IGNORED_MINTS
            for mint in all_mints:
                diff_tok = post_map.get(mint, 0.0) - pre_map.get(mint, 0.0)
                if diff_tok > 0 and eff_delta < -0.04:
                    token_buys[mint] = token_buys.get(mint, 0.0) + abs(eff_delta)
                elif diff_tok < 0 and eff_delta > 0.01:
                    token_sells[mint] = token_sells.get(mint, 0.0) + eff_delta

        closed_mints = [m for m in token_buys if m in token_sells and token_buys[m] >= 0.05]
        if not closed_mints:
            return "inconclusive", 0.0, 0.0, 0

        total_spent = sum(token_buys[m] for m in closed_mints)
        total_returned = sum(token_sells[m] for m in closed_mints)
        wins_count = sum(1 for m in closed_mints if token_sells[m] > token_buys[m] * 1.20)
        win_rate = (wins_count / len(closed_mints)) * 100.0
        max_single_hit = max(((token_sells[m] - token_buys[m]) / token_buys[m]) * 100.0 for m in closed_mints)
        realized_roi_pct = ((total_returned - total_spent) / total_spent) * 100.0

        if win_rate >= 45.0 and (realized_roi_pct >= 40.0 or (max_single_hit >= 100.0 and realized_roi_pct >= 15.0)):
            return "elite", round(realized_roi_pct, 1), round(max_single_hit, 1), max(wins_count, 1)

        if len(closed_mints) >= 2 and (realized_roi_pct < -15.0 or win_rate < 35.0):
            return "loss", round(realized_roi_pct, 1), round(max_single_hit, 1), 0

        return "inconclusive", round(realized_roi_pct, 1), round(max_single_hit, 1), wins_count
    except Exception:
        return "inconclusive", 0.0, 0.0, 0

def discover_winning_wallets(top_pairs, wallets_db, vip_db):
    now_ts = time.time()
    sol_price = get_sol_usd_price()

    wallets_db = {
        w: info for w, info in wallets_db.items()
        if (now_ts - info.get("last_seen", 0)) < (7 * 86400)
    }

    cleaned_vip = {}
    for w, info in vip_db.items():
        if info.get("banned"):
            if now_ts < info.get("banned_until", 0):
                cleaned_vip[w] = info
            continue
        last_act = info.get("last_active") or now_ts
        if (now_ts - last_act) <= (5 * 86400):
            cleaned_vip[w] = info
    vip_db = cleaned_vip

    sorted_pairs = sorted(
        top_pairs,
        key=lambda p: float((p.get("priceChange") or {}).get("h1") or 0),
        reverse=True
    )[:6]

    new_candidates = {}

    for pair in sorted_pairs:
        pair_addr = pair.get("pairAddress")
        target_ca = (pair.get("baseToken") or {}).get("address")
        curr_tok = (pair.get("baseToken") or {}).get("symbol", "GEM")
        created_ms = pair.get("pairCreatedAt") or 0
        created_sec = created_ms / 1000.0

        if not pair_addr or not target_ca or created_sec <= 0:
            continue

        try:
            res = rpc_single_call("getSignaturesForAddress", [pair_addr, {"limit": 25}], timeout=8)
            raw_sigs = res.get("result") or []

            early_sigs = [
                s["signature"] for s in raw_sigs
                if not s.get("err") and s.get("blockTime")
                and 0 <= (s["blockTime"] - created_sec) <= 5400
            ][:8]

            tx_results = rpc_batch_transactions(early_sigs, limit=8)
            time.sleep(0.30)

            for result in tx_results:
                meta = result.get("meta") or {}
                pre_tb = meta.get("preTokenBalances") or []
                post_tb = meta.get("postTokenBalances") or []
                raw_keys = (result.get("transaction") or {}).get("message", {}).get("accountKeys", [])
                account_keys = [k.get("pubkey") if isinstance(k, dict) else k for k in raw_keys]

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
                        if owner in vip_db:
                            continue

                        post_amt = float((tb.get("uiTokenAmount") or {}).get("uiAmount") or 0)
                        pre_amt = pre_map.get(owner, 0.0)

                        if post_amt > 0 and pre_amt == 0:
                            eff_delta = get_wallet_effective_sol_delta(owner, meta, account_keys, sol_price)
                            sol_spent = abs(eff_delta) if eff_delta < 0 else 0.0

                            if 0.25 <= sol_spent <= 30.0:
                                new_candidates[owner] = curr_tok
                                if owner not in wallets_db:
                                    wallets_db[owner] = {"wins": 1, "last_seen": now_ts, "tokens": [curr_tok]}
                                else:
                                    won_tokens = wallets_db[owner].get("tokens") or []
                                    if curr_tok not in won_tokens:
                                        won_tokens.append(curr_tok)
                                        wallets_db[owner]["tokens"] = won_tokens[-10:]
                                        wallets_db[owner]["wins"] = len(won_tokens)
                                    wallets_db[owner]["last_seen"] = now_ts
        except Exception:
            continue

    for w_stored, w_info in wallets_db.items():
        if w_stored not in vip_db and w_stored not in new_candidates:
            tok_name = (w_info.get("tokens") or ["GEM"])[0]
            new_candidates[w_stored] = tok_name

    prioritized = sorted(
        new_candidates.keys(),
        key=lambda o: wallets_db.get(o, {}).get("wins", 1),
        reverse=True
    )[:5]

    for owner in prioritized:
        if owner in vip_db:
            continue
        status, roi, max_hit, real_wins = audit_wallet_realized_pnl(owner)
        time.sleep(0.30)
        if status == "elite":
            tok_name = new_candidates[owner]
            vip_db[owner] = {
                "label": f"Whale_{tok_name}",
                "wins": real_wins,
                "roi_pct": roi,
                "max_hit_pct": max_hit,
                "manual": False,
                "consecutive_losses": 0,
                "last_active": now_ts,
                "banned": False,
                "added_at": now_cairo_str()
            }
        elif status == "loss":
            vip_db[owner] = {
                "banned": True,
                "banned_until": now_ts + (7 * 86400)
            }
            wallets_db.pop(owner, None)

    sorted_w = sorted(
        wallets_db.items(),
        key=lambda x: (x[1].get("wins", 0), x[1].get("last_seen", 0)),
        reverse=True
    )
    return dict(sorted_w[:80]), vip_db

def _check_single_wallet(wallet, is_vip=False):
    found_mints = []
    try:
        sol_price = get_sol_usd_price()
        time.sleep(0.25)
        res = rpc_single_call("getSignaturesForAddress", [wallet, {"limit": 10}], timeout=7)
        raw_sigs = res.get("result") or []

        lookback = 7200 if is_vip else 3600
        tx_limit = 5 if is_vip else 3
        sigs = [s["signature"] for s in raw_sigs
                if not s.get("err") and (time.time() - (s.get("blockTime") or 0) <= lookback)][:tx_limit]

        tx_results = rpc_batch_transactions(sigs, limit=tx_limit)
        for result in tx_results:
            meta = result.get("meta") or {}
            post_tb = meta.get("postTokenBalances") or []
            pre_tb = meta.get("preTokenBalances") or []
            raw_keys = (result.get("transaction") or {}).get("message", {}).get("accountKeys", [])
            account_keys = [k.get("pubkey") if isinstance(k, dict) else k for k in raw_keys]

            eff_delta = get_wallet_effective_sol_delta(wallet, meta, account_keys, sol_price)
            sol_spent = abs(eff_delta) if eff_delta < 0 else 0.0
            if sol_spent < 0.15:
                continue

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

    active_vips = {w: info for w, info in vip_db.items() if not info.get("banned")}
    sorted_vips = sorted(active_vips.items(), key=lambda x: x[1].get("roi_pct", 0), reverse=True)
    vip_list = [w for w, _ in sorted_vips[:15]]
    regular_wallets = [w for w, info in wallets_db.items() if w not in vip_db and info.get("wins", 1) >= 2][:8]

    tasks = [(w, True) for w in vip_list] + [(w, False) for w in regular_wallets]
    if not tasks:
        return {}, {}

    with ThreadPoolExecutor(max_workers=2) as executor:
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
# 5. درع RugCheck المشدد (0 Insiders + فحص السيولة الحقيقية + حصة المطور)
# ==========================================
def check_rugcheck_strict(ca, is_vip_pick=False):
    try:
        url = f"https://api.rugcheck.xyz/v1/tokens/{ca}/report"
        res = requests.get(url, timeout=10)
        if res.status_code == 404:
            time.sleep(1.0)
            res = requests.get(url, timeout=10)

        if res.status_code == 404:
            if ca.endswith("pump") and is_vip_pick:
                return True, "عملة Pump.fun حديثة (قيد الفهرسة — دخول حوت VIP)"
            return False, "مرفوض (عملة غير مفهرسة في RugCheck)"

        if res.status_code == 200:
            data = res.json()
            risks = data.get("risks") or []
            token_meta = data.get("token") or {}
            rug_score = float(data.get("score") or 0)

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

            fatal_keywords = [
                "freeze", "mint", "honeypot", "transfer fee",
                "rug", "lp unlocked", "low liquidity", "single holder"
            ]
            for r in risks:
                r_name = str(r.get("name") or "").lower()
                if any(k in r_name for k in fatal_keywords):
                    return False, f"مرفوض ({r.get('name')})"

            markets = data.get("markets") or []
            if markets:
                max_rc_liq = 0.0
                for m in markets:
                    lp = m.get("lp") or {}
                    liq_usd = float(lp.get("usd") or m.get("liquidityUSD") or 0)
                    if liq_usd > max_rc_liq:
                        max_rc_liq = liq_usd
                if 0 < max_rc_liq < MIN_RUGCHECK_LIQ:
                    return False, f"مرفوض (سيولة RugCheck منخفضة: {max_rc_liq:,.0f}$)"

            creator_pct = float(data.get("creatorBalancePercentage") or 0)
            if creator_pct > MAX_DEV_HOLD_PCT:
                return False, f"مرفوض (المطور يحتفظ بـ {creator_pct:.1f}%)"

            if rug_score > 100:
                return False, f"مرفوض (درجة خطر عالية: {rug_score:.0f})"

            dev_txt = "Dev SOLD" if creator_pct == 0 else f"Dev {creator_pct:.1f}%"
            return True, f"مؤمّن (Score: {rug_score:.0f} | 0 Insiders | {dev_txt})"

        return False, "تعذر التحقق"
    except Exception:
        return False, "تعذر الفحص"

def get_ai_analysis(t):
    if not GEMINI_API_KEY:
        return "عملة نظيفة تماماً (0 Insiders) بدون صلاحيات تجميد أو طباعة وتفوق واضح للمشترين."
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
        vip_note = "تم رصد دخول حوت نخبة عليها! " if t.get("vip_wallets") else ""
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
    return "رصد ذكي بزخم شرائي وعقد خالٍ من المطلعين والتجميد."

# ==========================================
# 6. المحرك الرئيسي (V9.4)
# ==========================================
def fetch_geckoterminal_new_cas():
    found = []
    urls = [
        "https://api.geckoterminal.com/api/v2/networks/solana/new_pools?page=1",
        "https://api.geckoterminal.com/api/v2/networks/solana/trending_pools?page=1"
    ]
    headers = {"Accept": "application/json", "User-Agent": "Mozilla/5.0"}
    for u in urls:
        try:
            r = requests.get(u, headers=headers, timeout=10)
            if r.status_code == 200:
                for item in (r.json().get("data") or []):
                    rel = (item.get("relationships") or {}).get("base_token", {}).get("data", {})
                    tid = rel.get("id", "")
                    if tid.startswith("solana_"):
                        ca = tid.replace("solana_", "").strip()
                        if ca and ca not in IGNORED_MINTS:
                            found.append(ca)
        except Exception:
            pass
    return found

def run_hybrid_radar():
    global _RPC_429_COUNT
    _RPC_429_COUNT = 0

    if not acquire_lock():
        print("دورة سابقة قيد التنفيذ حالياً، تم تخطي التداخل.")
        return

    try:
        auto_reset_old_records_once()
        check_telegram_commands()
        monitor_active_trades()

        history = load_json(HISTORY_FILE, {})
        wallets_db = load_json(WALLETS_FILE, {})
        vip_db = load_json(VIP_WALLETS_FILE, {})

        candidate_cas = set(fetch_geckoterminal_new_cas())

        endpoints = [
            "https://api.dexscreener.com/token-profiles/latest/v1",
            "https://api.dexscreener.com/token-boosts/latest/v1",
            "https://api.dexscreener.com/token-boosts/top/v1",
            "https://api.dexscreener.com/latest/dex/search?q=pumpswap",
            "https://api.dexscreener.com/latest/dex/search?q=pump",
            "https://api.dexscreener.com/latest/dex/search?q=raydium",
            "https://api.dexscreener.com/latest/dex/search?q=sol",
            "https://api.dexscreener.com/latest/dex/search?q=meme"
        ]

        def fetch_ep(url):
            found = []
            headers = {"User-Agent": "Mozilla/5.0"}
            try:
                r = requests.get(url, headers=headers, timeout=10)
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

        with ThreadPoolExecutor(max_workers=5) as ex:
            for res_list in ex.map(fetch_ep, endpoints):
                candidate_cas.update(res_list)

        initial_cas = list(candidate_cas)
        now_ms = time.time() * 1000
        all_valid_pairs = []
        pairs_map = {}

        for i in range(0, len(initial_cas), 25):
            batch = ",".join(initial_cas[i:i+25])
            try:
                res = requests.get(f"https://api.dexscreener.com/latest/dex/tokens/{batch}", timeout=12)
                if res.status_code != 200:
                    continue
                pairs = res.json().get("pairs") or []
            except Exception:
                continue

            for p in pairs:
                if p.get("chainId") != "solana":
                    continue
                ca = (p.get("baseToken") or {}).get("address")
                liq = float((p.get("liquidity") or {}).get("usd", 0))
                if ca and liq > float((pairs_map.get(ca, {}).get("liquidity") or {}).get("usd", 0)):
                    pairs_map[ca] = p

        for ca, pair in pairs_map.items():
            liq = float((pair.get("liquidity") or {}).get("usd", 0))
            created_at = pair.get("pairCreatedAt") or now_ms
            age_hours = (now_ms - created_at) / (1000 * 3600)
            price_change = pair.get("priceChange") or {}
            change_1h = float(price_change.get("h1") or 0)
            change_24h = float(price_change.get("h24") or 0)
            if (change_1h >= 20 or change_24h >= 40) and liq >= 5000 and age_hours <= 48:
                all_valid_pairs.append(pair)

        updated_wallets, updated_vips = discover_winning_wallets(all_valid_pairs, wallets_db, vip_db)
        save_json(WALLETS_FILE, updated_wallets)
        save_json(VIP_WALLETS_FILE, updated_vips)

        smart_wallet_hits, vip_wallet_hits = scan_all_smart_wallets(updated_wallets, updated_vips)
        extra_wallet_cas = (set(smart_wallet_hits.keys()) | set(vip_wallet_hits.keys())) - set(pairs_map.keys())

        if extra_wallet_cas:
            extra_list = list(extra_wallet_cas)
            for i in range(0, len(extra_list), 25):
                batch = ",".join(extra_list[i:i+25])
                try:
                    res = requests.get(f"https://api.dexscreener.com/latest/dex/tokens/{batch}", timeout=12)
                    if res.status_code == 200:
                        for p in (res.json().get("pairs") or []):
                            if p.get("chainId") == "solana":
                                ca = (p.get("baseToken") or {}).get("address")
                                liq = float((p.get("liquidity") or {}).get("usd", 0))
                                if ca and liq > float((pairs_map.get(ca, {}).get("liquidity") or {}).get("usd", 0)):
                                    pairs_map[ca] = p
                except Exception:
                    continue

        preliminary_gems = []
        for ca, pair in pairs_map.items():
            try:
                price = float(pair.get("priceUsd") or 0)
                liq = float((pair.get("liquidity") or {}).get("usd", 0))
                mc = float(pair.get("marketCap") or pair.get("fdv") or 0)
                dex_name = pair.get("dexId", "PUMPSWAP").upper()
                created_at = pair.get("pairCreatedAt") or now_ms
                age_mins = max(round((now_ms - created_at) / (1000 * 60), 1), 1.0)
                age_hours = round(age_mins / 60.0, 2)

                price_change = pair.get("priceChange") or {}
                change_5m = float(price_change.get("m5") or 0)
                change_1h = float(price_change.get("h1") or 0)

                if price <= 0 or mc <= 0 or not should_notify(ca, history):
                    continue

                matched_vips = vip_wallet_hits.get(ca, [])
                matched_wallets = smart_wallet_hits.get(ca, [])
                is_vip_pick = len(matched_vips) > 0
                has_any_wallet = is_vip_pick or len(matched_wallets) > 0

                if age_mins < 4 or age_hours > 18.0:
                    continue

                liq_to_mc_ratio = liq / mc
                if mc < 12000 or mc > 800000:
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
                buy_ratio_5m = round((buys_5m / max(total_5m, 1)) * 100)
                buy_ratio_1h = round((buys_1h / max(total_1h, 1)) * 100)

                if has_any_wallet:
                    if liq < MIN_LIQUIDITY or liq_to_mc_ratio < 0.05:
                        continue
                    if not is_vip_pick and (buy_ratio_5m < 52 or total_5m < 5):
                        continue
                else:
                    if dex_name == "RAYDIUM":
                        continue
                    if liq < MIN_BALANCED_LIQ or liq_to_mc_ratio < 0.08:
                        continue
                    if change_5m < -5.0 or change_5m > 160.0 or change_1h < 10.0:
                        continue
                    if total_5m < 8 or total_1h < 25 or vol_5m < 1500:
                        continue
                    if buy_ratio_5m < 58 or buy_ratio_1h < 54:
                        continue

                base = pair.get("baseToken") or {}
                liq_bonus = (liq_to_mc_ratio * 220)
                vip_bonus = len(matched_vips) * 800
                smart_bonus = len(matched_wallets) * 350
                score = vip_bonus + smart_bonus + liq_bonus + (buy_ratio_5m * 1.8) + (vol_5m / 700)

                preliminary_gems.append({
                    "ca": ca,
                    "name": base.get("name", "Unknown"),
                    "symbol": base.get("symbol", "GEM"),
                    "dex": dex_name,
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
        candidates_to_audit = preliminary_gems[:12]
        final_gems = []

        if candidates_to_audit:
            with ThreadPoolExecutor(max_workers=4) as ex:
                future_map = {
                    ex.submit(check_rugcheck_strict, g["ca"], len(g["vip_wallets"]) > 0): g
                    for g in candidates_to_audit
                }
                for fut in as_completed(future_map):
                    gem = future_map[fut]
                    is_safe, safety_text = fut.result()
                    if is_safe:
                        gem["safety"] = safety_text
                        final_gems.append(gem)

        active_vip_count = len([v for v in updated_vips.values() if not v.get("banned")])

        final_gems.sort(key=lambda x: x["score"], reverse=True)
        top_gems = final_gems[:2]

        if not top_gems:
            print(
                f"[V9.4] فحص {len(pairs_map)} عملة | مرشحة: {len(preliminary_gems)} | آمنة: {len(final_gems)} "
                f"| VIP: {active_vip_count} | قيد المتابعة: {len(updated_wallets)} "
                f"| إشارات VIP: {len(vip_wallet_hits)} | إشارات ذكية: {len(smart_wallet_hits)} | RPC 429: {_RPC_429_COUNT}"
            )
            return

        ai_notes_map = {}
        with ThreadPoolExecutor(max_workers=2) as ex:
            ai_futures = {ex.submit(get_ai_analysis, g): g["ca"] for g in top_gems}
            for fut in as_completed(ai_futures):
                ai_notes_map[ai_futures[fut]] = fut.result()

        now_str = now_cairo_str("%d-%m-%Y %H:%M")

        header = (
            f"🎰 <b>رادار الجواهر وحيتان النخبة (V9.4) — ({len(top_gems)}) فرص مؤمّنة</b>\n"
            f"💼 <b>خطة الـ {PORTFOLIO_TOTAL:.0f}$:</b> ادخل بـ <b>{ENTRY_AMOUNT:.0f}$</b> | حيتان VIP: <b>{active_vip_count}</b> | قيد المتابعة: <b>{len(updated_wallets)}</b> | <code>{now_str}</code>"
        )
        send_telegram(header)

        for idx, t in enumerate(top_gems, 1):
            ai_note = ai_notes_map.get(t["ca"], "رصد ذكي بزخم شرائي وعقد خالٍ من المطلعين والتجميد.")
            is_vip = len(t["vip_wallets"]) > 0
            tg = calculate_dynamic_targets(t["mc"], t["liq"], t["buy_ratio_5m"], is_vip=is_vip)

            p_be = t["price"] * tg["be_mult"]
            p_t1 = t["price"] * tg["t1_mult"]
            p_t2 = t["price"] * tg["t2_mult"]
            p_t3 = t["price"] * tg["t3_mult"]
            p_sl = t["price"] * tg["sl_mult"]

            # حساب دقيق للأرباح الصافية لكل جزء مباع (50% ثم 25% ثم 25%) بعد خصم FEE_PCT
            part_t1 = ENTRY_AMOUNT * 0.50
            part_t2 = ENTRY_AMOUNT * 0.25
            part_t3 = ENTRY_AMOUNT * 0.25

            usd_be = ENTRY_AMOUNT * (((tg["be_mult"] - 1) * 100.0 - FEE_PCT) / 100.0)
            usd_t1 = part_t1 * (((tg["t1_mult"] - 1) * 100.0 - FEE_PCT) / 100.0)
            usd_t2 = part_t2 * (((tg["t2_mult"] - 1) * 100.0 - FEE_PCT) / 100.0)
            usd_t3 = part_t3 * (((tg["t3_mult"] - 1) * 100.0 - FEE_PCT) / 100.0)
            usd_sl = ENTRY_AMOUNT * (((tg["sl_mult"] - 1) * 100.0 - FEE_PCT) / 100.0)

            dex_url = f"https://dexscreener.com/solana/{t['ca']}"
            rug_url = f"https://rugcheck.xyz/tokens/{t['ca']}"

            src_wallets_for_trade = []
            if t["vip_wallets"]:
                w_sample = t["vip_wallets"][0]
                w_info = updated_vips.get(w_sample) or {}
                w_label = w_info.get("label", f"{w_sample[:6]}...{w_sample[-4:]}")
                w_roi = w_info.get("roi_pct", 0)
                roi_badge = f" (+{w_roi:,.0f}% ROI)" if w_roi > 0 else ""
                gmgn_url = f"https://gmgn.ai/sol/address/{w_sample}"
                consensus_txt = f" (إجماع {len(t['vip_wallets'])} حيتان!)" if len(t["vip_wallets"]) > 1 else ""
                source_tag = f"👑 <b>صيد حوت نخبة{consensus_txt}:</b> <a href='{gmgn_url}'>{w_label}{roi_badge}</a>"
                strat_name = "VIP_WHALE"
                src_wallets_for_trade = t["vip_wallets"]
            elif t["smart_wallets"]:
                w_sample = t["smart_wallets"][0]
                gmgn_url = f"https://gmgn.ai/sol/address/{w_sample}"
                source_tag = f"🐋 <b>إشارة محفظة مرشحة ({len(t['smart_wallets'])}):</b> <a href='{gmgn_url}'>{w_sample[:6]}...{w_sample[-4:]}</a>"
                strat_name = "SMART_WALLET"
                src_wallets_for_trade = t["smart_wallets"]
            else:
                source_tag = f"💎 <b>زخم عالي الجودة:</b> سيولة {t['liq']:,.0f}$ ({t['liq_ratio']}% من الماركت كاب)"
                strat_name = "BALANCED_GEM"

            opened, monitor_status = auto_open_trade(
                t["ca"], t["symbol"], t["dex"], t["price"], strat_name, tg, source_wallets=src_wallets_for_trade
            )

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
                f"🎯 <b>الأهداف المخصصة تلقائياً ({tg['profile']} — {monitor_status}):</b>\n"
                f"  🛡️ <b>درع الربح (+{usd_be:.2f}$):</b> عند <code>{fmt_price(p_be)}$</code>\n"
                f"  1️⃣ <b>الهدف الأول ({tg['t1_mult']}x | صافي ~+{usd_t1:.2f}$):</b> بيع 50% عند <code>{fmt_price(p_t1)}$</code>\n"
                f"  2️⃣ <b>الهدف الثاني ({tg['t2_mult']}x | صافي ~+{usd_t2:.2f}$):</b> بيع 25% عند <code>{fmt_price(p_t2)}$</code>\n"
                f"  3️⃣ <b>الهدف الثالث ({tg['t3_mult']}x | صافي ~+{usd_t3:.2f}$ 🚀):</b> بيع الباقي عند <code>{fmt_price(p_t3)}$</code>\n"
                f"  🛑 <b>وقف الخسارة المخصص ({usd_sl:+.2f}$):</b> <code>{fmt_price(p_sl)}$</code>\n"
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
