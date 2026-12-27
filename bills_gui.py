#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
YSBills — a-Shell 个人收支记账
本地 HTTP 服务 + internalbrowser 图形界面（架构参考 BariStore）

使用方法（在 a-Shell 中）：
  python bills_gui.py            # 图形界面
  python bills_gui.py help       # 命令行帮助
  sh bills --install             # 安装为 ysbills 命令

数据与原版 bills.py 共用同一个 account.db
设置保存在 settings.json
"""

import os
import sys
import csv
import json
import sqlite3
import threading
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else os.getcwd()
DB_FILE = os.path.join(BASE_DIR, "account.db")
CSV_FILE = os.path.join(BASE_DIR, "export_bill.csv")
OCR_INBOX_FILE = os.path.join(BASE_DIR, "ocr_inbox.txt")
OCR_INBOX_IMG = os.path.join(BASE_DIR, "ocr_inbox.jpg")
SETTINGS_FILE = os.path.join(BASE_DIR, "settings.json")
TIME_FMT = "%Y-%m-%d %H:%M:%S"
SECRET_KEY = os.urandom(8).hex()
PORT = 8765
APP_VERSION = "1.8.4"

DEFAULT_SETTINGS = {
    "theme": "system",          # system | light | dark
    "accent": "blue",           # 强调色
    "glass_level": 50,          # iOS 27 液态玻璃滑块: 0(清透) - 50(标准) - 100(磨砂)
    "currency": "¥",            # 显示符号
    "base_currency": "CNY",     # 本位币 ISO
    "default_tx_currency": "",  # 空=跟随本位币
    "default_type": "支出",
    "quick_categories": ["餐饮", "交通", "学习", "购物", "住房", "娱乐", "工资", "红包", "日用", "医疗"],
    "haptics": True,
    "confirm_delete": True,
    "sort_by": "time_desc",
    "month_budget": 0,
}


# 可切换强调色（近似 iOS 系统色）
ACCENT_PALETTE = {
    "blue":    {"label": "蓝色", "main": "#007aff", "light": "#64d2ff", "dark": "#0a84ff", "mid": "#0a84ff"},
    "purple":  {"label": "紫色", "main": "#af52de", "light": "#d4a0ff", "dark": "#bf5af2", "mid": "#bf5af2"},
    "pink":    {"label": "粉色", "main": "#ff2d55", "light": "#ff6b8a", "dark": "#ff375f", "mid": "#ff375f"},
    "red":     {"label": "红色", "main": "#ff3b30", "light": "#ff6961", "dark": "#ff453a", "mid": "#ff453a"},
    "orange":  {"label": "橙色", "main": "#ff9500", "light": "#ffb340", "dark": "#ff9f0a", "mid": "#ff9f0a"},
    "yellow":  {"label": "黄色", "main": "#ffcc00", "light": "#ffd60a", "dark": "#ffd60a", "mid": "#ffd60a"},
    "green":   {"label": "绿色", "main": "#34c759", "light": "#30d158", "dark": "#30d158", "mid": "#30d158"},
    "mint":    {"label": "薄荷", "main": "#00c7be", "light": "#63e6e2", "dark": "#63e6e2", "mid": "#00c7be"},
    "teal":    {"label": "青色", "main": "#30b0c7", "light": "#40c8e0", "dark": "#40c8e0", "mid": "#40c8e0"},
    "indigo":  {"label": "靛蓝", "main": "#5856d6", "light": "#7d7aff", "dark": "#5e5ce6", "mid": "#5e5ce6"},
}

# 常用币种：ISO -> 符号 / 名称
CURRENCY_META = {
    "CNY": {"symbol": "¥", "name": "人民币"},
    "USD": {"symbol": "$", "name": "美元"},
    "EUR": {"symbol": "€", "name": "欧元"},
    "GBP": {"symbol": "£", "name": "英镑"},
    "JPY": {"symbol": "¥", "name": "日元"},
    "KRW": {"symbol": "₩", "name": "韩元"},
    "HKD": {"symbol": "HK$", "name": "港币"},
    "TWD": {"symbol": "NT$", "name": "新台币"},
    "AUD": {"symbol": "A$", "name": "澳元"},
    "CAD": {"symbol": "C$", "name": "加元"},
    "SGD": {"symbol": "S$", "name": "新加坡元"},
    "CHF": {"symbol": "Fr", "name": "瑞士法郎"},
}
RATES_CACHE_FILE = os.path.join(BASE_DIR, "rates_cache.json")



_settings_cache = None
_settings_mtime = None


def load_settings():
    """带 mtime 缓存，避免每次请求都读盘。"""
    global _settings_cache, _settings_mtime
    try:
        mtime = os.path.getmtime(SETTINGS_FILE)
        if _settings_cache is not None and _settings_mtime == mtime:
            return dict(_settings_cache)
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        merged = dict(DEFAULT_SETTINGS)
        merged.update({k: v for k, v in data.items() if k in DEFAULT_SETTINGS})
        _settings_cache = merged
        _settings_mtime = mtime
        return dict(merged)
    except Exception:
        return dict(DEFAULT_SETTINGS)


def save_settings(data):
    global _settings_cache, _settings_mtime
    merged = dict(DEFAULT_SETTINGS)
    merged.update({k: v for k, v in data.items() if k in DEFAULT_SETTINGS})
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(merged, f, ensure_ascii=False, indent=2)
    try:
        _settings_mtime = os.path.getmtime(SETTINGS_FILE)
    except Exception:
        _settings_mtime = None
    _settings_cache = merged
    return merged


def init_db():
    conn = get_db()
    c = conn.cursor()
    c.execute('''
        CREATE TABLE IF NOT EXISTS bills (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            type TEXT NOT NULL,
            category TEXT NOT NULL,
            amount REAL NOT NULL,
            note TEXT DEFAULT '',
            created_at TEXT
        )
    ''')
    conn.commit()
    c.execute("PRAGMA table_info(bills)")
    cols = [row[1] for row in c.fetchall()]
    if "created_at" not in cols:
        c.execute("ALTER TABLE bills ADD COLUMN created_at TEXT")
        conn.commit()
    if "currency" not in cols:
        c.execute("ALTER TABLE bills ADD COLUMN currency TEXT DEFAULT ''")
        conn.commit()
    if "rate" not in cols:
        c.execute("ALTER TABLE bills ADD COLUMN rate REAL DEFAULT 1.0")
        conn.commit()
    conn.close()



def _http_json(url, timeout=8):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "YSBills/1.6"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_rates(base="CNY"):
    """获取 base -> 其他币种 的汇率。1 base = rates[X] X。返回 (rates_dict, date_str, source)"""
    base = (base or "CNY").upper()
    rates = {base: 1.0}
    source = ""
    date_str = datetime.now().strftime("%Y-%m-%d")
    # 1) frankfurter (ECB)
    try:
        data = _http_json(f"https://api.frankfurter.app/latest?from={base}")
        if data.get("rates"):
            rates.update({k.upper(): float(v) for k, v in data["rates"].items()})
            rates[base] = 1.0
            date_str = data.get("date") or date_str
            source = "ECB/Frankfurter"
            return rates, date_str, source
    except Exception:
        pass
    # 2) open.er-api fallback
    try:
        data = _http_json(f"https://open.er-api.com/v6/latest/{base}")
        if data.get("result") == "success" and data.get("rates"):
            rates.update({k.upper(): float(v) for k, v in data["rates"].items()})
            rates[base] = 1.0
            date_str = (data.get("time_last_update_utc") or "")[:16] or date_str
            source = "open.er-api"
            return rates, date_str, source
    except Exception:
        pass
    return rates, date_str, "offline"


def load_rates_cache():
    try:
        with open(RATES_CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_rates_cache(payload):
    try:
        with open(RATES_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def get_rates(force=False, allow_network=True):
    """带缓存的汇率。rates[code] = 1 base 可兑换多少 code。
    allow_network=False 时只读本地缓存，不阻塞启动/首屏。
    """
    settings = load_settings()
    base = (settings.get("base_currency") or "CNY").upper()
    cache = load_rates_cache()
    now_ts = datetime.now().timestamp()
    cache_ok = (
        cache.get("base") == base
        and cache.get("rates")
        and (force or now_ts - float(cache.get("ts") or 0) < 3600)
    )
    if not force and cache.get("base") == base and cache.get("rates"):
        # 有缓存：未过期直接返回；过期但禁止联网时也先返回旧缓存
        if now_ts - float(cache.get("ts") or 0) < 3600:
            return cache
        if not allow_network:
            cache = dict(cache)
            cache["source"] = (cache.get("source") or "cache") + "+stale"
            return cache
    elif not allow_network:
        # 无可用缓存且禁止联网
        return {
            "base": base,
            "rates": {base: 1.0},
            "date": "",
            "source": "pending",
            "ts": 0,
            "updated_at": "",
        }
    if not force and cache_ok:
        return cache
    rates, date_str, source = fetch_rates(base)
    if cache.get("base") == base and cache.get("rates"):
        merged = dict(cache["rates"])
        merged.update(rates)
        rates = merged
    payload = {
        "base": base,
        "rates": rates,
        "date": date_str,
        "source": source,
        "ts": now_ts,
        "updated_at": datetime.now().strftime(TIME_FMT),
    }
    if source != "offline" or not cache.get("rates"):
        save_rates_cache(payload)
    elif cache.get("rates"):
        cache = dict(cache)
        cache["source"] = cache.get("source") or "cache"
        return cache
    return payload


def rate_to_base(tx_currency, base_currency, rates_map):
    """把 1 单位交易币 换成 本位币数量。rates_map 是 1 base = x quote。"""
    tx = (tx_currency or base_currency or "CNY").upper()
    base = (base_currency or "CNY").upper()
    if tx == base:
        return 1.0
    rates_map = rates_map or {}
    # rates[tx] = 多少 tx 等于 1 base => 1 tx = 1/rates[tx] base
    r = rates_map.get(tx)
    if r and r > 0:
        return 1.0 / r
    # 若 rates 以其他基准，尝试交叉
    return 1.0


def base_amount(amount, rate):
    try:
        return round(float(amount) * float(rate or 1), 2)
    except Exception:
        return round(float(amount or 0), 2)



def get_db():
    """统一连接：WAL + 适度同步，减少磁盘抖动。"""
    conn = sqlite3.connect(DB_FILE, timeout=5.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
    except Exception:
        pass
    return conn


def get_all_bills(conn=None):
    settings = load_settings()
    base = (settings.get("base_currency") or "CNY").upper()
    own = conn is None
    if own:
        conn = get_db()
    c = conn.cursor()
    c.execute(
        "SELECT id, type, category, amount, note, created_at, "
        "COALESCE(currency, ''), COALESCE(rate, 1.0) FROM bills ORDER BY id DESC"
    )
    rows = c.fetchall()
    if own:
        conn.close()
    out = []
    for r in rows:
        cur = (r[6] or base).upper()
        rate = float(r[7] or 1.0) or 1.0
        amt = float(r[3] or 0)
        out.append({
            "id": r[0], "type": r[1], "category": r[2], "amount": amt,
            "note": r[4] or "", "created_at": r[5] or "",
            "currency": cur, "rate": rate,
            "amount_base": base_amount(amt, rate),
        })
    return out


def get_stats(conn=None):
    """一次扫描完成大部分汇总，减少往返。"""
    expr = "amount * COALESCE(NULLIF(rate, 0), 1)"
    own = conn is None
    if own:
        conn = get_db()
    c = conn.cursor()
    now = datetime.now()
    month_prefix = now.strftime("%Y-%m")
    today_str = now.strftime("%Y-%m-%d")
    today = now.date()
    week_start = today.fromordinal(today.toordinal() - today.weekday())
    week_prefix = week_start.strftime("%Y-%m-%d")
    # 条件聚合：一条 SQL 拿到主指标
    c.execute(
        f"""
        SELECT
          COALESCE(SUM(CASE WHEN type='收入' THEN {expr} END), 0),
          COALESCE(SUM(CASE WHEN type='支出' THEN {expr} END), 0),
          COALESCE(SUM(CASE WHEN type='收入' AND created_at LIKE ? THEN {expr} END), 0),
          COALESCE(SUM(CASE WHEN type='支出' AND created_at LIKE ? THEN {expr} END), 0),
          COALESCE(SUM(CASE WHEN type='收入' AND created_at >= ? THEN {expr} END), 0),
          COALESCE(SUM(CASE WHEN type='支出' AND created_at >= ? THEN {expr} END), 0),
          COALESCE(SUM(CASE WHEN type='支出' AND created_at LIKE ? THEN {expr} END), 0),
          COUNT(*),
          COALESCE(SUM(CASE WHEN created_at LIKE ? THEN 1 ELSE 0 END), 0)
        FROM bills
        """,
        (
            month_prefix + "%",
            month_prefix + "%",
            week_prefix,
            week_prefix,
            today_str + "%",
            today_str + "%",
        ),
    )
    row = c.fetchone()
    income, expend, m_income, m_expend, w_income, w_expend, today_expend, count, today_count = row
    c.execute(
        f"SELECT category, SUM({expr}) as s FROM bills WHERE type='支出' "
        "GROUP BY category ORDER BY s DESC LIMIT 8"
    )
    top_cats = [{"category": r[0], "amount": round(r[1], 2)} for r in c.fetchall()]
    if own:
        conn.close()
    day_of_month = max(1, now.day)
    daily_avg = round(m_expend / day_of_month, 2) if m_expend else 0
    return {
        "income": round(income, 2),
        "expend": round(expend, 2),
        "balance": round(income - expend, 2),
        "month_income": round(m_income, 2),
        "month_expend": round(m_expend, 2),
        "week_income": round(w_income, 2),
        "week_expend": round(w_expend, 2),
        "top_categories": top_cats,
        "daily_avg": daily_avg,
        "today_expend": round(today_expend, 2),
        "today_count": int(today_count or 0),
        "count": int(count or 0),
    }


def get_categories(conn=None):
    own = conn is None
    if own:
        conn = get_db()
    c = conn.cursor()
    c.execute("SELECT DISTINCT category FROM bills ORDER BY category")
    cats = [r[0] for r in c.fetchall()]
    if own:
        conn.close()
    return cats


def build_app_state():
    """单连接组装 /api/state，避免三次开关库。"""
    conn = get_db()
    try:
        bills = get_all_bills(conn)
        stats = get_stats(conn)
        categories = get_categories(conn)
    finally:
        conn.close()
    s = load_settings()
    s["_version"] = APP_VERSION
    return {
        "bills": bills,
        "stats": stats,
        "categories": categories,
        "settings": s,
        "rates": get_rates(force=False, allow_network=False),
        "currency_meta": CURRENCY_META,
    }


def add_bill(bill_type, category, amount, note="", currency="", rate=1.0):
    now = datetime.now().strftime(TIME_FMT)
    settings = load_settings()
    base = (settings.get("base_currency") or "CNY").upper()
    currency = (currency or base).upper()
    rate = float(rate or 1.0) or 1.0
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        "INSERT INTO bills (type, category, amount, note, created_at, currency, rate) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (bill_type, category, amount, note, now, currency, rate)
    )
    conn.commit()
    bill_id = c.lastrowid
    conn.close()
    return bill_id


def get_bill(bill_id):
    settings = load_settings()
    base = (settings.get("base_currency") or "CNY").upper()
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        "SELECT id, type, category, amount, note, created_at, "
        "COALESCE(currency, ''), COALESCE(rate, 1.0) FROM bills WHERE id=?",
        (bill_id,)
    )
    r = c.fetchone()
    conn.close()
    if not r:
        return None
    cur = (r[6] or base).upper()
    rate = float(r[7] or 1.0) or 1.0
    amt = float(r[3] or 0)
    return {
        "id": r[0], "type": r[1], "category": r[2], "amount": amt,
        "note": r[4] or "", "created_at": r[5] or "",
        "currency": cur, "rate": rate, "amount_base": base_amount(amt, rate),
    }



def delete_bill(bill_id):
    bill = get_bill(bill_id)
    if not bill:
        return False, None
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("DELETE FROM bills WHERE id=?", (bill_id,))
    conn.commit()
    ok = c.rowcount > 0
    conn.close()
    return ok, bill if ok else None


def restore_bill(bill):
    """撤销删除：尽量恢复原时间戳与汇率"""
    settings = load_settings()
    base = (settings.get("base_currency") or "CNY").upper()
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        "INSERT INTO bills (type, category, amount, note, created_at, currency, rate) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            bill["type"], bill["category"], bill["amount"], bill.get("note") or "",
            bill.get("created_at") or datetime.now().strftime(TIME_FMT),
            (bill.get("currency") or base).upper(),
            float(bill.get("rate") or 1.0) or 1.0,
        )
    )
    conn.commit()
    new_id = c.lastrowid
    conn.close()
    return new_id


def import_csv_rows(rows):
    settings = load_settings()
    base = (settings.get("base_currency") or "CNY").upper()
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    n = 0
    for r in rows:
        t = (r.get("type") or "").strip()
        cat = (r.get("category") or "").strip()
        try:
            amount = float(r.get("amount") or 0)
        except Exception:
            continue
        if t not in ("收入", "支出") or not cat or amount <= 0:
            continue
        note = (r.get("note") or "").strip()
        created = (r.get("created_at") or "").strip() or datetime.now().strftime(TIME_FMT)
        currency = (r.get("currency") or base).upper()
        try:
            rate = float(r.get("rate") or 1.0) or 1.0
        except Exception:
            rate = 1.0
        c.execute(
            "INSERT INTO bills (type, category, amount, note, created_at, currency, rate) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (t, cat, amount, note, created, currency, rate)
        )
        n += 1
    conn.commit()
    conn.close()
    return n


def update_bill(bill_id, bill_type, category, amount, note="", currency="", rate=1.0):
    settings = load_settings()
    base = (settings.get("base_currency") or "CNY").upper()
    currency = (currency or base).upper()
    rate = float(rate or 1.0) or 1.0
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        "UPDATE bills SET type=?, category=?, amount=?, note=?, currency=?, rate=? WHERE id=?",
        (bill_type, category, amount, note, currency, rate, bill_id)
    )
    conn.commit()
    ok = c.rowcount > 0
    conn.close()
    return ok


def clear_all_bills():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("DELETE FROM bills")
    conn.commit()
    n = c.rowcount
    conn.close()
    return n



def parse_ocr_text(text, categories=None):
    """从快捷指令 OCR 文本中提取记账字段。"""
    import re
    text = (text or "").strip()
    categories = categories or []
    result = {
        "ok": bool(text),
        "type": "支出",
        "amount": None,
        "category": "",
        "note": "",
        "currency": "",
        "confidence": 0.0,
        "raw": text,
        "hints": [],
    }
    if not text:
        result["hints"].append("文本为空")
        return result

    # 币种线索
    cur = ""
    if re.search(r"[\$＄]|USD|美元", text, re.I):
        cur = "USD"
    elif re.search(r"€|EUR|欧元", text, re.I):
        cur = "EUR"
    elif re.search(r"£|GBP|英镑", text, re.I):
        cur = "GBP"
    elif re.search(r"HK\$|HKD|港币|港元", text, re.I):
        cur = "HKD"
    elif re.search(r"¥|￥|CNY|人民币|RMB", text, re.I):
        cur = "CNY"
    result["currency"] = cur

    # 收入线索
    if re.search(r"退款|入账|收款|红包|转账到账|工资|奖金|收入", text):
        result["type"] = "收入"
        result["confidence"] += 0.15

    # 金额：优先关键词附近
    amount = None
    patterns = [
        r"(?:实付|实付金额|应付|合计|总计|消费|支付|付款|订单金额|金额)[^\d]{0,8}([0-9]+(?:\.[0-9]{1,2})?)",
        r"[￥¥$＄€£]\s*([0-9]+(?:\.[0-9]{1,2})?)",
        r"([0-9]+(?:\.[0-9]{1,2})?)\s*元",
    ]
    for pat in patterns:
        ms = re.findall(pat, text)
        if ms:
            # 取合理范围内最大金额（排除日期等）
            cands = []
            for m in ms:
                try:
                    v = float(m)
                    if 0.01 <= v <= 1000000:
                        cands.append(v)
                except Exception:
                    pass
            if cands:
                amount = max(cands)
                result["confidence"] += 0.35
                break
    if amount is None:
        # 退而求其次：所有金额样数字
        nums = re.findall(r"\b([0-9]+\.[0-9]{2})\b", text)
        cands = []
        for n in nums:
            try:
                v = float(n)
                if 0.01 <= v <= 1000000:
                    cands.append(v)
            except Exception:
                pass
        if cands:
            amount = max(cands)
            result["confidence"] += 0.2
            result["hints"].append("未匹配关键词，已取文本中最大金额")
    result["amount"] = amount

    # 分类：关键词表 + 已有分类
    keyword_map = [
        (["美团", "饿了么", "餐饮", "食堂", "外卖", "火锅", "咖啡", "奶茶", "餐厅"], "餐饮"),
        (["滴滴", "出租", "地铁", "公交", "高铁", "火车", "机票", "加油", "停车"], "交通"),
        (["淘宝", "京东", "拼多多", "超市", "商场", "购物"], "购物"),
        (["房租", "水电", "物业", "燃气", "宽带"], "住房"),
        (["电影", "游戏", "会员", "视频", "音乐", "娱乐"], "娱乐"),
        (["医院", "药店", "医保", "诊疗"], "医疗"),
        (["学费", "课程", "书店", "教育"], "学习"),
        (["工资", "奖金"], "工资"),
        (["红包", "转账"], "红包"),
    ]
    cat = ""
    for keys, name in keyword_map:
        if any(k in text for k in keys):
            cat = name
            result["confidence"] += 0.2
            break
    if not cat:
        for c in categories:
            if c and c in text:
                cat = c
                result["confidence"] += 0.15
                break
    if not cat:
        cat = "其他" if result["type"] == "支出" else "其他收入"
        result["hints"].append("未识别分类，已填默认值")
    result["category"] = cat

    # 备注：取商户/标题行
    note = ""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    skip = re.compile(r"^(合计|总计|实付|金额|订单|时间|日期|\d)")
    for ln in lines[:8]:
        if skip.search(ln):
            continue
        if re.fullmatch(r"[0-9.¥￥$￥\s]+", ln):
            continue
        if len(ln) >= 2:
            note = ln[:40]
            break
    result["note"] = note
    if amount:
        result["confidence"] = min(0.98, result["confidence"] + 0.1)
    else:
        result["hints"].append("未能识别金额，请手动填写")
    return result


def read_ocr_inbox():
    if not os.path.exists(OCR_INBOX_FILE):
        return ""
    try:
        with open(OCR_INBOX_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        try:
            with open(OCR_INBOX_FILE, "r", encoding="utf-8-sig") as f:
                return f.read().strip()
        except Exception:
            return ""


def clear_ocr_inbox():
    try:
        if os.path.exists(OCR_INBOX_FILE):
            open(OCR_INBOX_FILE, "w", encoding="utf-8").close()
    except Exception:
        pass



PAGE_HTML = r'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="default">
<meta name="theme-color" content="#f5f5f7" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#000000" media="(prefers-color-scheme: dark)">
<title>YSBills</title>
<style>
:root {
  --bg: #f5f5f7; --card: #ffffff; --label: #000000;
  --label2: rgba(60,60,67,0.6); --label3: rgba(60,60,67,0.3);
  --sep: rgba(60,60,67,0.29); --fill: rgba(120,120,128,0.2);
  --blue: #007aff; --green: #34c759; --red: #ff3b30; --orange: #ff9500;
  --accent: #007aff; --accent-light: #64d2ff; --accent-dark: #0a84ff; --accent-mid: #0a84ff;
  --accent-soft: color-mix(in srgb, var(--accent) 14%, transparent);
  --accent-glow: color-mix(in srgb, var(--accent) 42%, transparent);
  --gray: #8e8e93; --gray4: #d1d1d6; --gray5: #e5e5ea; --gray6: #f5f5f7;
  --safe-t: env(safe-area-inset-top, 0px); --safe-b: env(safe-area-inset-bottom, 0px);
  --tab-h: 49px;
  --spring: cubic-bezier(0.32, 0.72, 0, 1);
  --ease-out: cubic-bezier(0.23, 1, 0.32, 1);
  --ease-in-out: cubic-bezier(0.77, 0, 0.175, 1);
  --duration-press: 0.1s;
  --spring-bounce: cubic-bezier(0.34, 1.56, 0.64, 1);
  --spring-elastic: cubic-bezier(0.28, 1.2, 0.32, 1);
  --spring-dock: cubic-bezier(0.22, 1, 0.36, 1);
  --spring-dock-thumb: cubic-bezier(0.34, 1.15, 0.32, 1);
  --dock-size: 64px;
  --dock-item: 54px;
  --dock-pad: 6px;
  --dock-slot: 72px;   /* 单项宽度，iOS 27 更宽触控区 */
  --dock-gap: 6px;
  --fab-size: 64px;
  /* 液态玻璃材质 */
  --glass-bg: rgba(255, 255, 255, 0.55);
  --glass-bg-strong: rgba(255, 255, 255, 0.72);
  --glass-border: rgba(255, 255, 255, 0.7);
  --glass-highlight: rgba(255, 255, 255, 0.85);
  --glass-shadow: 0 6px 24px rgba(0, 0, 0, 0.06), 0 1px 4px rgba(0, 0, 0, 0.03);
  --glass-inset: inset 0 1px 0 rgba(255, 255, 255, 0.65), inset 0 -0.5px 0 rgba(0, 0, 0, 0.04);
  --glass-blur: saturate(200%) blur(40px) brightness(1.08);
  /* iOS 26+ 大圆角体系 */
  --r-xs: 12px;
  --r-sm: 16px;
  --r-md: 22px;
  --r-lg: 28px;
  --r-xl: 36px;
  --r-2xl: 44px;
  --r-pill: 999px;
}
html.theme-dark, html.theme-dark:root {
  --bg: #000000; --card: #1c1c1e; --label: #ffffff;
  --label2: rgba(235,235,245,0.6); --label3: rgba(235,235,245,0.3);
  --sep: rgba(84,84,88,0.65); --fill: rgba(120,120,128,0.36);
  --gray4: #3a3a3c; --gray5: #2c2c2e; --gray6: #1c1c1e;
  --glass-bg: rgba(40, 40, 42, 0.48);
  --glass-bg-strong: rgba(44, 44, 46, 0.62);
  --glass-border: rgba(255, 255, 255, 0.14);
  --glass-highlight: rgba(255, 255, 255, 0.18);
  --glass-shadow: 0 12px 40px rgba(0, 0, 0, 0.45), 0 2px 8px rgba(0, 0, 0, 0.3);
  --glass-inset: inset 0 1px 0 rgba(255, 255, 255, 0.14), inset 0 -0.5px 0 rgba(0, 0, 0, 0.3);
  --glass-blur: saturate(180%) blur(40px) brightness(1.05);
}
@media (prefers-color-scheme: dark) {
  html.theme-system, html.theme-system:root {
    --glass-bg: rgba(40, 40, 42, 0.48);
    --glass-bg-strong: rgba(44, 44, 46, 0.62);
    --glass-border: rgba(255, 255, 255, 0.14);
    --glass-highlight: rgba(255, 255, 255, 0.18);
    --glass-shadow: 0 12px 40px rgba(0, 0, 0, 0.45), 0 2px 8px rgba(0, 0, 0, 0.3);
    --glass-inset: inset 0 1px 0 rgba(255, 255, 255, 0.14), inset 0 -0.5px 0 rgba(0, 0, 0, 0.3);
    --glass-blur: saturate(180%) blur(40px) brightness(1.05);
  }
}
@media (prefers-color-scheme: dark) {
  html.theme-system {
    --bg: #000000; --card: #1c1c1e; --label: #ffffff;
    --label2: rgba(235,235,245,0.6); --label3: rgba(235,235,245,0.3);
    --sep: rgba(84,84,88,0.65); --fill: rgba(120,120,128,0.36);
    --gray4: #3a3a3c; --gray5: #2c2c2e; --gray6: #1c1c1e;
  }
}
* { box-sizing: border-box; margin: 0; padding: 0; -webkit-tap-highlight-color: transparent; -webkit-touch-callout: none; }
html, body {
  height: 100%; font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "SF Pro Display", "PingFang SC", sans-serif;
  font-size: 17px; color: var(--label);
  background: var(--bg);
  -webkit-font-smoothing: antialiased; overflow-x: hidden;
  overscroll-behavior: none; /* 减少 a-Shell 内下拉刷新抢滚动 */
  -webkit-text-size-adjust: 100%;
}
button, a, .chip, .period-chip, .dock-item, .fab, .nav-btn, .set-row, .cell {
  -webkit-user-select: none;
  user-select: none;
  touch-action: manipulation; /* 去掉约 300ms 点击延迟 */
}
input, textarea {
  font-size: 16px; /* 防止 iOS 聚焦输入时整页缩放 */
  touch-action: manipulation;
}
.page, .sheet-mask, .sheet, .toast, .alert-mask {
  position: relative;
  z-index: 1;
}
.sheet-mask { z-index: 200; }
.sheet { z-index: 201; }
@keyframes fadeUp { from { opacity: 0; transform: translateY(12px); } to { opacity: 1; transform: translateY(0); } }
@keyframes fadeIn { from { opacity: 0; } to { opacity: 1; } }
@keyframes scaleIn { from { opacity: 0; transform: scale(0.92); } to { opacity: 1; transform: scale(1); } }
@keyframes numberFlash { 0% { transform: scale(1); } 40% { transform: scale(1.08); } 100% { transform: scale(1); } }
@keyframes rowOut { to { opacity: 0; transform: translateX(-40px); height: 0; margin: 0; padding-top: 0; padding-bottom: 0; } }
@keyframes pulse { 0%,100% { transform: scale(1); } 50% { transform: scale(1.04); } }
@keyframes pageInRight { from { opacity: 0; transform: translate3d(24px,0,0); } to { opacity: 1; transform: translate3d(0,0,0); } }
@keyframes pageInLeft { from { opacity: 0; transform: translate3d(-24px,0,0); } to { opacity: 1; transform: translate3d(0,0,0); } }
@keyframes pageOutLeft { from { opacity: 1; transform: translate3d(0,0,0); } to { opacity: 0; transform: translate3d(-16px,0,0); } }
@keyframes pageOutRight { from { opacity: 1; transform: translate3d(0,0,0); } to { opacity: 0; transform: translate3d(16px,0,0); } }
@keyframes dockPop {
  0% { transform: scale(1); }
  35% { transform: scale(1.22); }
  60% { transform: scale(0.94); }
  100% { transform: scale(1); }
}
@keyframes fabBounce {
  0% { transform: scale(1) rotate(0deg); }
  30% { transform: scale(0.82) rotate(8deg); }
  55% { transform: scale(1.12) rotate(-4deg); }
  75% { transform: scale(0.96) rotate(2deg); }
  100% { transform: scale(1) rotate(0deg); }
}
@keyframes fabIdle {
  0%, 100% { transform: scale(1); }
  50% { transform: scale(1.03); }
}
@keyframes dockIn {
  0% { transform: translateY(24px) scale(0.9); opacity: 0; }
  60% { transform: translateY(-4px) scale(1.03); opacity: 1; }
  100% { transform: translateY(0) scale(1); opacity: 1; }
}
@keyframes thumbSnap {
  0% { transform: scale(0.85); }
  50% { transform: scale(1.08); }
  100% { transform: scale(1); }
}
@keyframes sectionIn { from { opacity: 0; transform: translateY(16px); } to { opacity: 1; transform: translateY(0); } }
@keyframes switchOn { from { transform: scale(0.9); opacity: 0.6; } to { transform: scale(1); opacity: 1; } }
@keyframes chipPop { 0% { transform: scale(0.85); opacity: 0; } 100% { transform: scale(1); opacity: 1; } }

/* —— Liquid Glass 公共材质 —— */
.glass {
  background: var(--glass-bg);
  backdrop-filter: var(--glass-blur);
  -webkit-backdrop-filter: var(--glass-blur);
  border: 0.5px solid var(--glass-border);
  box-shadow: var(--glass-shadow), var(--glass-inset);
  position: relative;
  overflow: hidden;
}
.glass::before {
  content: "";
  position: absolute;
  inset: 0;
  border-radius: inherit;
  pointer-events: none;
  background: linear-gradient(
    165deg,
    var(--glass-highlight) 0%,
    transparent 42%,
    transparent 58%,
    rgba(0,0,0,0.03) 100%
  );
  opacity: 0.9;
}
.glass-strong {
  background: var(--glass-bg-strong);
  backdrop-filter: saturate(220%) blur(48px) brightness(1.1);
  -webkit-backdrop-filter: saturate(220%) blur(48px) brightness(1.1);
  border: 0.5px solid var(--glass-border);
  box-shadow: var(--glass-shadow), var(--glass-inset);
  position: relative;
  overflow: hidden;
}
.glass-strong::before {
  content: "";
  position: absolute;
  inset: 0;
  border-radius: inherit;
  pointer-events: none;
  background: linear-gradient(180deg, var(--glass-highlight) 0%, transparent 45%);
}


.nav {
  position: sticky; top: 0; z-index: 50;
  background: var(--bg);
  border-bottom: 0.5px solid transparent;
  /* 全屏自有 WebView 时需要刘海安全区；a-Shell 有栏时仍可为 0 */
  padding-top: var(--safe-t);
  transition: border-color 0.25s, background 0.25s;
}
.nav.scrolled {
  background: var(--bg);
  border-bottom-color: color-mix(in srgb, var(--sep) 40%, transparent);
}
html.theme-dark .nav,
html.theme-dark .nav.scrolled {
  background: var(--bg);
}
@media (prefers-color-scheme: dark) {
  html.theme-system .nav, html.theme-system .nav.scrolled { background: var(--bg); }
}

.nav-bar {
  height: 36px; display: flex; align-items: center; justify-content: center;
  padding: 0 20px;
}
.nav-bar-plain { justify-content: center; }
.nav-title {
  font-size: 15px; font-weight: 600; letter-spacing: -0.2px;
  opacity: 0; transform: translateY(4px);
  transition: opacity 0.22s, transform 0.22s var(--spring);
}
.nav-title.show { opacity: 1; transform: translateY(0); }
.nav-btn {
  border: none; background: transparent; color: var(--accent); font-size: 17px;
  padding: 8px 12px; margin: 0; border-radius: 980px;
  cursor: pointer; min-width: 64px; min-height: 36px;
  font-weight: 400; letter-spacing: -0.2px;
  transition: opacity 0.15s, transform 0.2s var(--spring), background 0.15s, box-shadow 0.15s;
  -webkit-tap-highlight-color: transparent;
  appearance: none; -webkit-appearance: none;
}
.nav-btn:active { opacity: 0.55; transform: scale(0.97); transition: transform 0.1s ease-out, opacity 0.1s ease-out; }
.nav-btn.bold { font-weight: 600; }
.nav-btn:disabled { opacity: 0.35; pointer-events: none; }
/* Sheet 顶部：取消 / 完成 —— 明确双态 */
.sheet-nav .nav-btn.cancel,
.sheet-nav .nav-btn.done {
  min-width: 72px !important;
  min-height: 36px !important;
  height: 36px !important;
  padding: 0 16px !important;
  margin: 0 !important;
  border-radius: 980px !important;
  font-size: 16px !important;
  line-height: 1 !important;
  display: inline-flex !important;
  align-items: center !important;
  justify-content: center !important;
  box-sizing: border-box !important;
}
.sheet-nav .nav-btn.cancel {
  color: var(--label) !important;
  background: rgba(120,120,128,0.16) !important;
  font-weight: 500 !important;
  box-shadow: none !important;
}
.sheet-nav .nav-btn.cancel:active {
  background: rgba(120,120,128,0.28) !important;
  transform: scale(0.96);
}
.sheet-nav .nav-btn.done {
  color: #ffffff !important;
  background: var(--accent) !important;
  font-weight: 600 !important;
  box-shadow: 0 2px 10px var(--accent-glow) !important;
}
.sheet-nav .nav-btn.done:active {
  opacity: 0.92 !important;
  transform: scale(0.96);
}
.sheet-nav .nav-btn.done:disabled {
  opacity: 0.5 !important;
  background: var(--gray) !important;
  box-shadow: none !important;
}
html.theme-dark .sheet-nav .nav-btn.cancel {
  background: rgba(120,120,128,0.32) !important;
}
@media (prefers-color-scheme: dark) {
  html.theme-system .sheet-nav .nav-btn.cancel {
    background: rgba(120,120,128,0.32) !important;
  }
}
.large-title { padding: 6px 22px 14px; }
.large-title h1 {
  font-size: 38px; font-weight: 700; letter-spacing: -0.6px; line-height: 1.12;
  background: linear-gradient(120deg, var(--label) 0%, color-mix(in srgb, var(--label) 72%, var(--accent)) 100%);
  -webkit-background-clip: text; background-clip: text;
  -webkit-text-fill-color: transparent;
}
html.theme-dark .large-title h1 {
  background: linear-gradient(120deg, #fff 0%, color-mix(in srgb, #fff 70%, var(--accent-light)) 100%);
  -webkit-background-clip: text; background-clip: text;
  -webkit-text-fill-color: transparent;
}
.large-sub {
  margin: 8px 0 0; font-size: 14px; font-weight: 500; color: var(--label2);
  letter-spacing: -0.1px;
}
.scroll { padding-bottom: calc(var(--tab-h) + var(--safe-b) + 36px); }

.hero {
  margin: 4px 16px 18px;
  background: var(--glass-bg-strong);
  backdrop-filter: saturate(220%) blur(40px) brightness(1.1);
  -webkit-backdrop-filter: saturate(220%) blur(40px) brightness(1.1);
  border-radius: var(--r-xl); padding: 24px 20px 18px;
  animation: scaleIn 0.55s var(--spring-bounce) both;
  border: 0.5px solid var(--glass-border);
  box-shadow: var(--glass-shadow), var(--glass-inset);
  position: relative;
  overflow: hidden;
}
.hero::before {
  content: "";
  position: absolute; inset: 0;
  border-radius: inherit; pointer-events: none;
  background: linear-gradient(145deg, var(--glass-highlight) 0%, transparent 40%, transparent 70%, rgba(0,0,0,0.03) 100%);
}
.hero::after {
  content: "";
  position: absolute;
  top: -40%; left: -20%;
  width: 70%; height: 80%;
  border-radius: 50%;
  background: radial-gradient(circle, color-mix(in srgb, var(--accent) 18%, transparent) 0%, transparent 70%);
  pointer-events: none;
}
.hero::after {
  content: ""; position: absolute; top: -40%; right: -20%; width: 60%; height: 90%;
  background: radial-gradient(circle, rgba(0,122,255,0.08) 0%, transparent 70%);
  pointer-events: none;
}
html.theme-dark .hero {
  background: linear-gradient(165deg, rgba(58,58,60,0.85) 0%, rgba(28,28,30,0.72) 100%);
  border-color: rgba(255,255,255,0.12);
  box-shadow: 0 12px 40px rgba(0,0,0,0.45), inset 0 1px 0 rgba(255,255,255,0.12);
}
html.theme-dark .hero::after {
  background: radial-gradient(circle, rgba(10,132,255,0.15) 0%, transparent 70%);
}
@media (prefers-color-scheme: dark) {
  html.theme-system .hero {
    background: linear-gradient(165deg, rgba(58,58,60,0.85) 0%, rgba(28,28,30,0.72) 100%);
    border-color: rgba(255,255,255,0.12);
    box-shadow: 0 12px 40px rgba(0,0,0,0.45), inset 0 1px 0 rgba(255,255,255,0.12);
  }
  html.theme-system .hero::after {
    background: radial-gradient(circle, rgba(10,132,255,0.15) 0%, transparent 70%);
  }
}
.hero-label { font-size: 13px; color: var(--label2); margin-bottom: 4px; }
.hero-balance {
  font-size: 44px; font-weight: 700; letter-spacing: -0.5px; font-variant-numeric: tabular-nums; line-height: 1.08;
}
.hero-balance.flash { animation: numberFlash 0.4s var(--spring); }
.hero-balance.pos { color: var(--green); }
.hero-balance.neg { color: var(--red); }
.hero-row { display: flex; margin-top: 16px; padding-top: 14px; border-top: 0.5px solid var(--sep); }
.hero-col { flex: 1; text-align: center; }
.hero-col + .hero-col { border-left: 0.5px solid var(--sep); }
.hero-col-label { font-size: 12px; color: var(--label2); margin-bottom: 2px; }
.hero-col-value { font-size: 17px; font-weight: 600; font-variant-numeric: tabular-nums; letter-spacing: -0.41px; }
.hero-col-value.green { color: var(--green); }
.hero-col-value.red { color: var(--red); }

.month-strip { margin: 0 16px 16px; display: flex; gap: 10px; animation: fadeUp 0.5s 0.05s var(--spring) both; }
.month-card {
  flex: 1;
  background: rgba(255,255,255,0.65);
  backdrop-filter: blur(8px);
  -webkit-backdrop-filter: blur(8px);
  border-radius: var(--r-lg); padding: 14px 16px;
  border: 0.5px solid rgba(255,255,255,0.55);
  box-shadow: 0 4px 16px rgba(0,0,0,0.04);
  transition: transform 0.2s var(--spring);
}
html.theme-dark .month-card { background: rgba(44,44,46,0.65); border-color: rgba(255,255,255,0.08); }
@media (prefers-color-scheme: dark) {
  html.theme-system .month-card { background: rgba(44,44,46,0.65); border-color: rgba(255,255,255,0.08); }
}
.month-card:active { transform: scale(0.97); transition: transform 0.1s ease-out; }
.month-card-label { font-size: 12px; color: var(--label2); }
.month-card-value { font-size: 18px; font-weight: 600; margin-top: 2px; font-variant-numeric: tabular-nums; }

.section { margin: 0 16px 20px; animation: fadeUp 0.5s 0.1s var(--spring) both; }
.section-header {
  font-size: 13px; color: var(--label2); text-transform: uppercase; letter-spacing: -0.08px;
  padding: 0 4px 6px; display: flex; justify-content: space-between; align-items: center;
}
.section-count { font-weight: 500; text-transform: none; }

.search-wrap { margin-bottom: 12px; position: relative; }
.search-input {
  width: 100%; height: 38px; border: none; border-radius: var(--r-md); background: var(--fill);
  padding: 0 12px 0 34px; font-size: 17px; color: var(--label); outline: none; -webkit-appearance: none;
  transition: background 0.2s, box-shadow 0.2s;
}
.search-input:focus { background: var(--card); box-shadow: 0 0 0 2px color-mix(in srgb, var(--accent) 35%, transparent); }
.search-icon { position: absolute; left: 10px; top: 50%; transform: translateY(-50%); color: var(--label3); font-size: 15px; pointer-events: none; }
.search-clear {
  position: absolute; right: 8px; top: 50%; transform: translateY(-50%); width: 20px; height: 20px;
  border-radius: 50%; border: none; background: var(--gray); color: #fff; font-size: 12px;
  display: none; align-items: center; justify-content: center; cursor: pointer;
}

.segmented { display: flex; background: var(--fill); border-radius: var(--r-md); padding: 3px; margin-bottom: 12px; position: relative; }
.segmented button {
  flex: 1; border: none; background: transparent; padding: 7px 0; font-size: 13px; font-weight: 500;
  color: var(--label); border-radius: var(--r-sm); cursor: pointer; position: relative; z-index: 1;
}
.seg-thumb {
  position: absolute; top: 3px; bottom: 3px; width: calc(33.333% - 1.33px); background: var(--card); border-radius: var(--r-sm);
  box-shadow: 0 1px 3px rgba(0,0,0,0.12), 0 1px 1px rgba(0,0,0,0.04);
  transition: transform 0.3s var(--spring); z-index: 0;
}

.chips { display: flex; gap: 8px; overflow-x: auto; padding: 0 0 8px; margin-bottom: 8px; -webkit-overflow-scrolling: touch; scrollbar-width: none; }
.chips::-webkit-scrollbar { display: none; }
.chip {
  flex-shrink: 0; height: 30px; padding: 0 13px; border-radius: var(--r-pill); font-size: 13px; font-weight: 500;
  display: inline-flex; align-items: center; background: var(--card); color: var(--accent);
  border: 1.5px solid var(--accent); cursor: pointer; transition: transform 0.22s var(--spring), background 0.22s var(--spring), color 0.22s var(--spring), opacity 0.22s var(--spring);
}
.chip:active { transform: scale(0.97); transition: transform 0.1s ease-out; }
.chip.active { background: var(--accent); color: #fff; box-shadow: 0 2px 8px var(--accent-glow); }

.group {
  background: #ffffff;
  border-radius: var(--r-md); overflow: hidden;
  border: 0.5px solid rgba(0,0,0,0.04);
  box-shadow: none;
}
html.theme-dark .group { background: rgba(44,44,46,0.78); border-color: rgba(255,255,255,0.08); }
@media (prefers-color-scheme: dark) {
  html.theme-system .group { background: rgba(44,44,46,0.78); border-color: rgba(255,255,255,0.08); }
}
.day-header { font-size: 13px; font-weight: 600; color: var(--label2); padding: 12px 16px 4px; background: var(--card); }
.cell {
  content-visibility: auto;
  contain-intrinsic-size: 56px;
  display: flex; align-items: center; min-height: 56px; padding: 10px 16px; position: relative; gap: 12px;
  transition: background 0.15s; touch-action: pan-y;
}
.cell:active { background: var(--gray5); }
.cell.leaving { animation: rowOut 0.28s var(--spring) forwards; overflow: hidden; }
.cell:not(.first)::before {
  content: ""; position: absolute; left: 60px; right: 0; top: 0; height: 0.5px; background: var(--sep);
}
.cell-icon {
  width: 40px; height: 40px; border-radius: var(--r-md); display: flex; align-items: center; justify-content: center;
  font-size: 16px; flex-shrink: 0; color: #fff; transition: transform 0.25s var(--spring-bounce);
}
.cell:active .cell-icon { transform: scale(0.9); }
.cell-icon.income { background: linear-gradient(135deg, #34c759, #30d158); }
.cell-icon.expend { background: linear-gradient(135deg, #ff3b30, #ff453a); }
.cell-body { flex: 1; min-width: 0; }
.cell-title { font-size: 17px; letter-spacing: -0.41px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.cell-sub { font-size: 13px; color: var(--label2); margin-top: 1px; }
.cell-trailing { text-align: right; flex-shrink: 0; }
.cell-amount { font-size: 17px; font-variant-numeric: tabular-nums; letter-spacing: -0.41px; }
.cell-amount.income { color: var(--green); }
.cell-delete {
  width: 28px; height: 28px; border-radius: 50%; border: none; background: var(--gray5); color: var(--red);
  font-size: 15px; display: flex; align-items: center; justify-content: center; cursor: pointer;
  margin-left: 6px; flex-shrink: 0; transition: transform 0.15s, background 0.15s;
}
.cell-delete:active { transform: scale(0.92); background: var(--gray4); transition: transform 0.1s ease-out, background 0.1s ease-out; }

.empty { text-align: center; padding: 52px 24px; animation: fadeIn 0.4s ease both; }
.empty-icon {
  width: 72px; height: 72px; border-radius: var(--r-xl); background: var(--gray5); display: flex;
  align-items: center; justify-content: center; font-size: 30px; margin: 0 auto 14px;
  /* pulse disabled for perf */
}
.empty-title { font-size: 17px; font-weight: 600; margin-bottom: 4px; }
.empty-desc { font-size: 15px; color: var(--label2); }

/* —— iOS 27 Liquid Glass Dock (左下) + FAB (右下) —— */
.dock-wrap {
  position: fixed;
  left: 0; right: 0; bottom: 0;
  z-index: 100;
  pointer-events: none;
  padding: 0 16px calc(14px + var(--safe-b));
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  animation: dockIn 0.4s var(--spring-dock) both;
}
.dock {
  position: relative;
  pointer-events: auto;
  display: flex;
  align-items: center;
  gap: var(--dock-gap);
  height: var(--dock-size);
  min-width: calc(var(--dock-slot) * 2 + var(--dock-gap) + var(--dock-pad) * 2);
  padding: var(--dock-pad) calc(var(--dock-pad) + 4px);
  box-sizing: border-box;
  border-radius: 999px;
  background: #ffffff;
  border: 0.5px solid rgba(0,0,0,0.06);
  box-shadow: none;
  transition: transform 0.25s var(--spring-dock);
  -webkit-transform: translateZ(0);
  transform: translateZ(0);
}
.dock:active { transform: translateZ(0) scale(0.98); transition: transform 0.1s ease-out; }
@media (prefers-color-scheme: dark) {
  html.theme-system .dock {
    background: #2c2c2e;
    border-color: rgba(255,255,255,0.1);
    box-shadow: none;
  }
}
html.theme-dark .dock {
  background: #2c2c2e;
  border-color: rgba(255,255,255,0.1);
  box-shadow: none;
}
.dock-thumb {
  position: absolute;
  top: var(--dock-pad); left: calc(var(--dock-pad) + 4px);
  width: var(--dock-slot); height: var(--dock-item);
  border-radius: 999px;
  background: var(--accent-soft);
  box-shadow: inset 0 0 0 0.5px color-mix(in srgb, var(--accent) 22%, transparent);
  transition: transform 0.42s var(--spring-dock-thumb);
  will-change: transform;
  z-index: 1;
  pointer-events: none;
  -webkit-transform: translate3d(0,0,0);
  transform: translate3d(0,0,0);
}
html.theme-dark .dock-thumb { background: color-mix(in srgb, var(--accent) 22%, transparent); }
@media (prefers-color-scheme: dark) {
  html.theme-system .dock-thumb { background: color-mix(in srgb, var(--accent) 22%, transparent); }
}
.dock-item {
  position: relative;
  z-index: 3;
  width: var(--dock-slot); height: var(--dock-item);
  border: none; background: transparent;
  border-radius: 999px;
  color: var(--label2);
  display: flex; flex-direction: column;
  align-items: center; justify-content: center;
  gap: 2px;
  font-size: 11px; font-weight: 500;
  letter-spacing: -0.1px;
  cursor: pointer;
  transition: color 0.32s var(--spring-dock), transform 0.28s var(--spring-dock);
}
.dock-item .dock-glyph {
  width: 24px; height: 24px;
  display: flex; align-items: center; justify-content: center;
  transition: transform 0.4s var(--spring-dock-thumb);
}
.dock-item .dock-glyph svg {
  width: 24px; height: 24px;
  stroke: currentColor; fill: none;
  stroke-width: 1.75; stroke-linecap: round; stroke-linejoin: round;
}
.dock-item.active { color: var(--accent); }
.dock-item.active .dock-glyph {
  transform: scale(1.12);
}
.dock-item:active { transform: scale(0.97); transition: transform 0.1s ease-out; }
.dock-item.tap-pulse .dock-glyph {
  animation: dockGlyphPulse 0.45s var(--spring-dock-thumb);
}
@keyframes dockGlyphPulse {
  0% { transform: scale(1); }
  40% { transform: scale(1.2); }
  100% { transform: scale(1.12); }
}

/* FAB 记一笔 + 识图（与 Dock 同高 60px） */
.fab-stack {
  position: relative;
  pointer-events: auto;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
  animation: dockIn 0.4s 0.04s var(--spring-dock) both;
}
.fab-secondary {
  width: 48px; height: 48px;
  border-radius: var(--r-pill);
  border: 0.5px solid rgba(0,0,0,0.06);
  background: #ffffff;
  color: var(--accent);
  display: flex; align-items: center; justify-content: center;
  cursor: pointer;
  box-shadow: none;
  transition: transform 0.35s var(--spring-elastic), opacity 0.2s;
  position: relative;
  overflow: hidden;
}
html.theme-dark .fab-secondary {
  background: rgba(44,44,46,0.78);
  border-color: rgba(255,255,255,0.12);
  color: var(--accent-light);
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.08);
}
.fab-secondary:active { transform: scale(0.96); transition: transform 0.1s ease-out; }
.fab {
  position: relative;
  pointer-events: auto;
  width: var(--fab-size); height: var(--fab-size);
  border-radius: var(--r-pill);
  border: 0.5px solid rgba(255,255,255,0.4);
  background: linear-gradient(160deg, var(--accent-light) 0%, var(--accent-mid) 45%, var(--accent) 100%);
  color: #fff;
  font-size: 34px;
  font-weight: 300;
  line-height: 1;
  display: flex; align-items: center; justify-content: center;
  cursor: pointer;
  box-shadow: none;
  transition: transform 0.35s var(--spring-elastic), box-shadow 0.28s;
  -webkit-tap-highlight-color: transparent;
  overflow: hidden;
}
.fab.bounce { animation: fabBounce 0.55s var(--spring-elastic); }
.fab.open {
  transform: scale(0.92) rotate(45deg);
  transition: transform 0.28s var(--spring-dock);
}
.fab::after {
  content: "";
  position: absolute; inset: 0;
  border-radius: inherit;
  background: linear-gradient(160deg, rgba(255,255,255,0.45) 0%, transparent 42%, transparent 60%, rgba(0,0,0,0.08) 100%);
  pointer-events: none;
}
.fab:active {
  transform: scale(0.96);
  transition: transform 0.1s ease-out;
}
.fab-label {
  position: absolute;
  bottom: calc(100% + 8px);
  left: 50%;
  transform: translateX(-50%);
  font-size: 11px;
  font-weight: 600;
  color: var(--label2);
  white-space: nowrap;
  opacity: 0;
  pointer-events: none;
  transition: opacity 0.2s;
}
/* content bottom padding for floating dock */
.scroll {
  padding-bottom: calc(108px + var(--safe-b)) !important;
}


/* period chips */
.period-bar { display: flex; gap: 8px; overflow-x: auto; margin-bottom: 12px; -webkit-overflow-scrolling: touch; scrollbar-width: none; }
.period-bar::-webkit-scrollbar { display: none; }
.period-chip {
  flex-shrink: 0; height: 30px; padding: 0 12px; border-radius: var(--r-pill);
  border: none; background: var(--fill); color: var(--label); font-size: 13px; font-weight: 500;
  cursor: pointer; transition: transform 0.22s var(--spring), background 0.22s var(--spring), color 0.22s var(--spring), opacity 0.22s var(--spring);
}
.period-chip.active { background: var(--label); color: var(--bg); }
.period-chip:active { transform: scale(0.97); transition: transform 0.1s ease-out; }

/* category bars */
.bar-row { display: flex; align-items: center; gap: 10px; padding: 10px 16px; position: relative; }
.bar-row + .bar-row::before {
  content: ""; position: absolute; left: 16px; right: 0; top: 0; height: 0.5px; background: var(--sep);
}
.bar-name { width: 64px; flex-shrink: 0; font-size: 14px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.bar-track { flex: 1; height: 8px; border-radius: var(--r-xs); background: var(--fill); overflow: hidden; }
.bar-fill { height: 100%; border-radius: var(--r-xs); background: var(--blue); transition: width 0.5s var(--spring); }
.bar-val { width: 72px; text-align: right; font-size: 13px; color: var(--label2); font-variant-numeric: tabular-nums; flex-shrink: 0; }

.mini-stats {
  display: flex; gap: 8px; margin: 0 16px 12px;
  animation: fadeUp 0.5s 0.08s var(--spring) both;
}
.mini-stat {
  flex: 1; background: var(--glass-bg);
  backdrop-filter: var(--glass-blur);
  -webkit-backdrop-filter: var(--glass-blur);
  border-radius: var(--r-lg); padding: 12px 14px;
  border: 0.5px solid var(--glass-border);
  box-shadow: var(--glass-inset);
  position: relative; overflow: hidden;
}
.mini-stat::before {
  content: ""; position: absolute; inset: 0; border-radius: inherit; pointer-events: none;
  background: linear-gradient(160deg, var(--glass-highlight) 0%, transparent 50%);
  opacity: 0.7;
}
html.theme-dark .mini-stat { background: rgba(44,44,46,0.65); border-color: rgba(255,255,255,0.08); }
@media (prefers-color-scheme: dark) {
  html.theme-system .mini-stat { background: rgba(44,44,46,0.65); border-color: rgba(255,255,255,0.08); }
}
.mini-stat-label { font-size: 11px; color: var(--label2); }
.mini-stat-value { font-size: 15px; font-weight: 600; margin-top: 2px; font-variant-numeric: tabular-nums; }

.toast-action {
  margin-left: 12px; color: #64d2ff; font-weight: 600; border: none; background: none;
  font-size: 15px; cursor: pointer; pointer-events: auto !important;
  padding: 4px 6px; min-height: 28px; display: inline-flex; align-items: center;
  touch-action: manipulation; -webkit-tap-highlight-color: transparent;
}
.toast-action:active { opacity: 0.65; }

/* Pages */
.page {
  display: none;
  will-change: transform, opacity;
}
.page.active { display: block; }
.page.enter-right { animation: pageInRight 0.38s var(--spring-dock) both; }
.page.enter-left { animation: pageInLeft 0.38s var(--spring-dock) both; }
.page.leave-left { display: block; animation: pageOutLeft 0.3s var(--spring-dock) both; pointer-events: none; }
.page.leave-right { display: block; animation: pageOutRight 0.3s var(--spring-dock) both; pointer-events: none; }

/* Settings */
.settings-page { min-height: 100vh; }

/* 设置子页 */
.set-subpage {
  display: none;
  animation: none;
}
.set-subpage.active {
  display: block;
  animation: setPageIn 0.32s var(--spring-dock) both;
}
@keyframes setPageIn {
  from { opacity: 0; transform: translateX(18px); }
  to { opacity: 1; transform: translateX(0); }
}
.set-back {
  color: var(--accent) !important;
  font-size: 17px !important;
  font-weight: 400 !important;
  min-width: 64px !important;
  justify-self: start;
  padding: 8px 4px !important;
}
#settings-nav-bar {
  display: grid;
  grid-template-columns: 1fr auto 1fr;
  align-items: center;
  width: 100%;
  padding: 0 8px;
  height: 36px;
  box-sizing: border-box;
}
#nav-title-settings { grid-column: 2; text-align: center; }
#settings-nav-bar > span { justify-self: end; }
.set-icon.teal { background: #30b0c7; }
.set-icon.red { background: var(--red); }
.set-icon.gray { background: var(--gray); }

.set-section {
  margin: 20px 16px;
  opacity: 0;
  transform: translateY(16px);
}
.page-settings-anim .set-section {
  animation: sectionIn 0.45s var(--spring) both;
}
.page-settings-anim .set-section:nth-child(1) { animation-delay: 0.04s; }
.page-settings-anim .set-section:nth-child(2) { animation-delay: 0.1s; }
.page-settings-anim .set-section:nth-child(3) { animation-delay: 0.16s; }
.page-settings-anim .set-section:nth-child(4) { animation-delay: 0.22s; }
.page-settings-anim .set-section:nth-child(5) { animation-delay: 0.28s; }
.set-section-title {
  font-size: 13px; color: var(--label2); text-transform: uppercase; letter-spacing: -0.08px;
  padding: 0 4px 6px;
}
.set-group {
  background: var(--glass-bg-strong);
  backdrop-filter: var(--glass-blur);
  -webkit-backdrop-filter: var(--glass-blur);
  border: 0.5px solid var(--glass-border);
  box-shadow: var(--glass-inset);
  border-radius: var(--r-md); overflow: hidden;
  border: 0.5px solid rgba(255,255,255,0.55);
  box-shadow: 0 4px 20px rgba(0,0,0,0.04);
}
html.theme-dark .set-group { background: rgba(44,44,46,0.78); border-color: rgba(255,255,255,0.08); }
@media (prefers-color-scheme: dark) {
  html.theme-system .set-group { background: rgba(44,44,46,0.78); border-color: rgba(255,255,255,0.08); }
}
.set-row {
  display: flex; align-items: center; min-height: 48px; padding: 10px 16px; gap: 12px; position: relative;
  cursor: pointer; transition: background 0.15s, transform 0.2s var(--spring);
}
.set-row:active { transform: scale(0.985); background: var(--gray5); }
.set-row + .set-row::before {
  content: ""; position: absolute; left: 16px; right: 0; top: 0; height: 0.5px; background: var(--sep);
}
.set-row.static { cursor: default; }
.set-row.static:active { background: transparent; transform: none; }
.set-icon {
  width: 32px; height: 32px; border-radius: var(--r-sm); display: flex; align-items: center; justify-content: center;
  font-size: 15px; color: #fff; flex-shrink: 0;
}
.set-icon.blue { background: var(--accent); }
.set-icon.accent { background: var(--accent); }
.set-icon.green { background: var(--green); }
.set-icon.orange { background: var(--orange); }
.set-icon.red { background: var(--red); }
.set-icon.gray { background: var(--gray); }
.set-icon.purple { background: #af52de; }
.set-body { flex: 1; min-width: 0; }
.set-title { font-size: 17px; letter-spacing: -0.41px; }
.set-sub { font-size: 13px; color: var(--label2); margin-top: 1px; }
.set-value { font-size: 17px; color: var(--label2); flex-shrink: 0; }
.set-chevron { color: var(--label3); font-size: 18px; flex-shrink: 0; margin-left: 4px; }

/* 强调色色点 */
.accent-swatches { display: flex; flex-wrap: wrap; gap: 12px; width: 100%; padding: 4px 0 2px; }
.accent-dot {
  width: 32px; height: 32px; border-radius: 50%; border: none; cursor: pointer;
  box-shadow: 0 2px 8px rgba(0,0,0,0.12), inset 0 1px 0 rgba(255,255,255,0.35);
  transition: transform 0.22s var(--spring), box-shadow 0.22s;
  position: relative;
}
.accent-dot:active { transform: scale(0.9); }
.accent-dot.active {
  box-shadow: 0 0 0 3px var(--bg), 0 0 0 5px var(--accent), 0 4px 12px var(--accent-glow);
  transform: scale(1.08);
}
.accent-dot.active::after {
  content: ""; position: absolute; inset: 9px; border-radius: 50%;
  background: #fff; box-shadow: 0 1px 2px rgba(0,0,0,0.2);
}
.opt-chip.active {
  background: var(--accent) !important; color: #fff !important;
  border-color: transparent;
}

.set-footer { font-size: 13px; color: var(--label2); padding: 8px 16px 0; line-height: 1.4; }
.guide-panel {
  display: none;
  padding: 0 16px 14px;
  background: var(--card);
  border-top: 0.5px solid var(--sep);
}
.guide-panel.open { display: block; animation: fadeUp 0.28s var(--spring) both; }
.guide-body {
  font-size: 13px; color: var(--label2); line-height: 1.5;
  background: var(--fill); border-radius: var(--r-md); padding: 14px 16px;
}
.guide-body p { margin: 0 0 8px; }
.guide-body p:last-child { margin-bottom: 0; }
.guide-body b { color: var(--label); font-weight: 600; }
.guide-body code, .guide-body pre {
  font-family: ui-monospace, "SF Mono", Menlo, monospace;
  font-size: 12px;
}
.guide-body code {
  background: rgba(0,0,0,0.06); padding: 1px 5px; border-radius: 4px;
}
html.theme-dark .guide-body code { background: rgba(255,255,255,0.08); }
.guide-body pre {
  background: rgba(0,0,0,0.06); border-radius: var(--r-xs);
  padding: 10px 12px; margin: 6px 0 10px; overflow-x: auto;
  white-space: pre-wrap; word-break: break-all; color: var(--label);
}
html.theme-dark .guide-body pre { background: rgba(255,255,255,0.08); }
.set-chevron.open { transform: rotate(90deg); display: inline-block; transition: transform 0.2s var(--spring); }
.set-chevron { transition: transform 0.2s var(--spring); display: inline-block; }

/* Toggle switch */
.switch {
  position: relative; width: 51px; height: 31px; flex-shrink: 0;
}
.switch input { opacity: 0; width: 0; height: 0; }
.switch-slider {
  position: absolute; inset: 0; background: var(--gray4); border-radius: var(--r-pill);
  transition: background 0.25s; cursor: pointer;
}
.switch-slider::before {
  content: ""; position: absolute; width: 27px; height: 27px; left: 2px; top: 2px;
  background: #fff; border-radius: 50%; transition: transform 0.25s var(--spring);
  box-shadow: 0 1px 3px rgba(0,0,0,0.2);
}
.switch input:checked + .switch-slider { background: var(--green); }
.switch input:checked + .switch-slider::before { transform: translateX(20px); }

/* Option picker chips in settings */
.opt-chips { display: flex; flex-wrap: wrap; gap: 8px; padding: 4px 0 8px; }
.opt-chip {
  height: 34px; padding: 0 14px; border-radius: var(--r-pill); border: 1.5px solid var(--sep);
  background: var(--card); font-size: 15px; color: var(--label); cursor: pointer;
  display: inline-flex; align-items: center;
  transition: transform 0.25s var(--spring), transform 0.2s var(--spring-bounce), background 0.25s var(--spring), transform 0.2s var(--spring-bounce), color 0.25s var(--spring), transform 0.2s var(--spring-bounce), opacity 0.25s var(--spring), transform 0.2s var(--spring-bounce);
}
.opt-chip.active {
  border-color: var(--blue);
  background: color-mix(in srgb, var(--blue) 12%, var(--card));
  color: var(--blue); font-weight: 600;
  animation: chipPop 0.3s var(--spring-bounce);
}
.opt-chip:active { transform: scale(0.97); transition: transform 0.1s ease-out; }

/* Sheet */
.sheet-mask {
  position: fixed; inset: 0; background: rgba(0,0,0,0.4); z-index: 200;
  opacity: 0; pointer-events: none; transition: opacity 0.3s;
}
.sheet-mask.show { opacity: 1; pointer-events: auto; }
.sheet {
  position: fixed; left: 0; right: 0; bottom: 0; max-height: 92vh;
  background: color-mix(in srgb, var(--bg) 72%, transparent);
  backdrop-filter: saturate(220%) blur(48px) brightness(1.06);
  -webkit-backdrop-filter: saturate(220%) blur(48px) brightness(1.06);
  border-radius: var(--r-2xl) var(--r-2xl) 0 0; z-index: 201;
  transform: translateY(100%); transition: transform 0.36s var(--spring), opacity 0.28s ease-out;
  display: flex; flex-direction: column; overflow: hidden;
  border-top: 0.5px solid rgba(255,255,255,0.4);
  box-shadow: 0 -8px 40px rgba(0,0,0,0.12);
}
.sheet.show { transform: translateY(0); }
/* 弹层打开时减弱底部毛玻璃合成压力，动画仍保留 */
body.sheet-open .dock,
body.sheet-open .fab-secondary {
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
}
body.sheet-open .dock-wrap { pointer-events: none; }
.sheet-nav {
  flex-shrink: 0;
  height: 58px;
  display: grid;
  grid-template-columns: 1fr auto 1fr;
  align-items: center;
  padding: 8px 16px;
  background: transparent;
  border-bottom: 0.5px solid var(--sep);
  gap: 8px;
  box-sizing: border-box;
}
.sheet-nav-title {
  grid-column: 2;
  text-align: center;
  font-size: 17px;
  font-weight: 600;
  letter-spacing: -0.41px;
  pointer-events: none;
  white-space: nowrap;
}
.sheet-nav .nav-btn.cancel { justify-self: start; }
.sheet-nav .nav-btn.done { justify-self: end; }
.sheet-body { flex: 1; overflow-y: auto; padding: 20px 16px calc(20px + var(--safe-b)); -webkit-overflow-scrolling: touch; }

.type-picker { display: flex; gap: 10px; margin-bottom: 18px; }
.type-option {
  flex: 1; height: 50px; border-radius: var(--r-lg); border: 0.5px solid var(--glass-border);
  background: var(--glass-bg-strong);
  backdrop-filter: blur(16px); -webkit-backdrop-filter: blur(16px);
  font-size: 17px; font-weight: 600; color: var(--label2); cursor: pointer;
  display: flex; align-items: center; justify-content: center; gap: 6px; transition: transform 0.25s var(--spring), background 0.25s var(--spring), color 0.25s var(--spring), opacity 0.25s var(--spring);
}
.type-option:active { transform: scale(0.97); transition: transform 0.1s ease-out; }
.type-option.income.active {
  background: color-mix(in srgb, var(--green) 16%, var(--card)); color: var(--green);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--green) 40%, transparent);
}
.type-option.expend.active {
  background: color-mix(in srgb, var(--red) 16%, var(--card)); color: var(--red);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--red) 40%, transparent);
}
.form-section {
  background: var(--glass-bg-strong);
  backdrop-filter: saturate(180%) blur(24px);
  -webkit-backdrop-filter: saturate(180%) blur(24px);
  border-radius: var(--r-lg); overflow: hidden; margin-bottom: 16px;
  border: 0.5px solid var(--glass-border);
  box-shadow: var(--glass-inset);
}
.form-row { display: flex; align-items: center; min-height: 48px; padding: 0 16px; position: relative; }
.form-row + .form-row::before {
  content: ""; position: absolute; left: 16px; right: 0; top: 0; height: 0.5px; background: var(--sep);
}
.form-label { width: 72px; flex-shrink: 0; font-size: 17px; }
.form-field {
  flex: 1; border: none; background: transparent; font-size: 17px; color: var(--label);
  padding: 12px 0; outline: none; -webkit-appearance: none; text-align: right; font-variant-numeric: tabular-nums;
}
.form-field::placeholder { color: var(--label3); }
.form-field:focus { color: var(--accent); }
.suggest { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 18px; }
.suggest span {
  height: 34px; padding: 0 14px; border-radius: var(--r-pill); background: var(--card); font-size: 15px;
  color: var(--blue); display: inline-flex; align-items: center; cursor: pointer;
  transition: transform 0.15s, background 0.15s;
}
.suggest span:active { transform: scale(0.94); background: var(--gray5); }
.btn-block {
  width: 100%; height: 52px; border: none; border-radius: var(--r-lg); background: var(--accent); color: #fff;
  font-size: 17px; font-weight: 600; letter-spacing: -0.41px; cursor: pointer;
  transition: opacity 0.15s, transform 0.2s var(--spring);
}
.btn-block:active { opacity: 0.75; transform: scale(0.98); }
.btn-block:disabled { opacity: 0.4; }
.btn-block.danger { background: var(--red); }

.success-overlay {
  position: fixed; inset: 0; z-index: 500; display: flex; align-items: center; justify-content: center;
  background: rgba(0,0,0,0.25); opacity: 0; pointer-events: none; transition: opacity 0.25s;
}
.success-overlay.show { opacity: 1; pointer-events: auto; }
.success-badge {
  width: 88px; height: 88px; border-radius: var(--r-lg); background: var(--card);
  display: flex; align-items: center; justify-content: center; font-size: 40px;
  box-shadow: 0 12px 40px rgba(0,0,0,0.18); transform: scale(0.6);
  transition: transform 0.35s var(--spring-bounce);
}
.success-overlay.show .success-badge { transform: scale(1); }

.toast {
  position: fixed; left: 50%; bottom: calc(88px + var(--safe-b));
  transform: translateX(-50%) translateY(16px);
  background: rgba(30,30,30,0.72); color: #fff;
  padding: 12px 20px; border-radius: var(--r-md); font-size: 15px; font-weight: 500; z-index: 300;
  opacity: 0; pointer-events: none; transition: opacity 0.25s, transform 0.3s var(--spring);
  max-width: 80%; text-align: center;
  backdrop-filter: saturate(200%) blur(36px) brightness(1.08); -webkit-backdrop-filter: saturate(200%) blur(36px) brightness(1.08);
  border: 0.5px solid rgba(255,255,255,0.12);
  box-shadow: 0 8px 28px rgba(0,0,0,0.2);
}
.toast.show { opacity: 1; pointer-events: auto !important; transform: translateX(-50%) translateY(0); z-index: 700 !important; }

.alert-mask {
  position: fixed; inset: 0; background: rgba(0,0,0,0.35); z-index: 400;
  display: flex; align-items: center; justify-content: center;
  opacity: 0; pointer-events: none; transition: opacity 0.22s; padding: 40px 32px;
}
.alert-mask.show { opacity: 1; pointer-events: auto; }
.alert-box {
  width: 100%; max-width: 270px; background: color-mix(in srgb, var(--card) 94%, transparent);
  backdrop-filter: blur(40px); -webkit-backdrop-filter: blur(40px); border-radius: var(--r-md); overflow: hidden;
  transform: scale(1.1); transition: transform 0.28s var(--spring-bounce); box-shadow: 0 10px 40px rgba(0,0,0,0.2);
}
.alert-mask.show .alert-box { transform: scale(1); }
.alert-content { padding: 20px 16px 16px; text-align: center; }
.alert-title { font-size: 17px; font-weight: 600; letter-spacing: -0.41px; margin-bottom: 4px; }
.alert-message { font-size: 13px; color: var(--label2); line-height: 1.35; }
.alert-actions { display: flex; border-top: 0.5px solid var(--sep); }
.alert-btn {
  flex: 1; height: 44px; border: none; background: transparent; font-size: 17px; cursor: pointer; color: var(--blue);
  transition: background 0.15s;
}
.alert-btn + .alert-btn { border-left: 0.5px solid var(--sep); }
.alert-btn:active { background: rgba(0,0,0,0.06); }
.alert-btn.cancel { font-weight: 400; }
.alert-btn.destructive { font-weight: 600; color: var(--red); }
.alert-btn.default { font-weight: 600; }
.loading { text-align: center; padding: 40px; color: var(--label2); font-size: 15px; }



.home-grid { display: block; }
.home-side-stats, .home-side-list { min-width: 0; }

/* ========== iPad / 宽屏独立布局 ========== */
html.device-ipad body {
  /* iPad 上背景略偏系统灰 */
}
@media (min-width: 768px) {
  html.device-ipad .page > .scroll,
  html.device-ipad .settings-page {
    max-width: 980px;
    margin: 0 auto;
    padding-left: 24px;
    padding-right: 24px;
  }
  html.device-ipad .large-title {
    padding: 12px 8px 18px;
  }
  html.device-ipad .large-title h1 {
    font-size: 42px;
  }
  html.device-ipad .nav-bar {
    max-width: 980px;
    margin: 0 auto;
  }

  /* 首页：上排统计 + 下排列表更疏朗 */
  html.device-ipad .hero {
    margin: 8px 0 20px;
    padding: 28px 28px 22px;
    border-radius: 28px;
  }
  html.device-ipad .hero-balance {
    font-size: 48px;
  }
  html.device-ipad .month-strip {
    margin: 0 0 18px;
    gap: 14px;
  }
  html.device-ipad .month-card {
    padding: 16px 18px;
    border-radius: 20px;
  }
  html.device-ipad .mini-stats {
    margin: 0 0 16px;
    gap: 12px;
  }
  html.device-ipad .section {
    margin: 0 0 22px;
  }
  html.device-ipad .section-header {
    padding-left: 4px;
  }

  /* 宽屏两栏：统计卡与列表区 */
  html.device-ipad .home-grid {
    display: grid;
    grid-template-columns: 1fr 1.15fr;
    gap: 20px;
    align-items: start;
  }
  html.device-ipad .home-grid .home-side-stats {
    display: flex;
    flex-direction: column;
    gap: 14px;
    position: sticky;
    top: 52px;
  }
  html.device-ipad .home-grid .home-side-list {
    min-width: 0;
  }

  /* Dock：居中、更宽 */
  html.device-ipad .dock-wrap {
    justify-content: center;
    gap: 28px;
    padding: 0 24px calc(20px + var(--safe-b));
  }
  html.device-ipad .dock {
    min-width: 280px;
    height: 68px;
    padding: 8px 12px;
  }
  html.device-ipad {
    --dock-slot: 88px;
    --dock-item: 52px;
    --dock-size: 68px;
    --fab-size: 68px;
  }
  html.device-ipad .dock-item {
    font-size: 12px;
  }
  html.device-ipad .fab-stack {
    gap: 12px;
  }

  /* Sheet：iPad 居中浮层，非贴底全宽 */
  html.device-ipad .sheet {
    left: 50%;
    right: auto;
    bottom: auto;
    top: 50%;
    width: min(520px, 92vw);
    max-height: min(780px, 88vh);
    border-radius: 28px;
    transform: translate(-50%, -46%) scale(0.96);
    opacity: 0;
    transition: transform 0.38s var(--spring), opacity 0.28s ease;
    box-shadow: 0 24px 80px rgba(0,0,0,0.18);
  }
  html.device-ipad .sheet.show {
    transform: translate(-50%, -50%) scale(1);
    opacity: 1;
  }
  html.device-ipad .sheet-mask {
    background: rgba(0,0,0,0.28);
  }
  html.device-ipad .sheet-body {
    padding: 24px 22px calc(24px + var(--safe-b));
  }

  /* 设置：居中卡片感 */
  html.device-ipad .set-group {
    border-radius: 20px;
  }
  html.device-ipad .set-section-title {
    padding-left: 4px;
  }
}

/* iPad 横屏 / 更大宽度：三栏统计更舒展 */
@media (min-width: 1024px) {
  html.device-ipad .page > .scroll,
  html.device-ipad .settings-page {
    max-width: 1100px;
  }
  html.device-ipad .home-grid {
    grid-template-columns: 0.95fr 1.25fr;
    gap: 28px;
  }
  html.device-ipad .hero-balance {
    font-size: 52px;
  }
  html.device-ipad .sheet {
    width: min(560px, 90vw);
  }
}

/* 非 iPad 的宽屏（少见）仅限宽，不做居中 Sheet */
@media (min-width: 768px) {
  html.device-phone .page > .scroll {
    max-width: 560px;
    margin: 0 auto;
  }
}

@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    animation-duration: 0.01ms !important;
    animation-iteration-count: 1 !important;
    transition-duration: 0.01ms !important;
  }
}

/* ===== YSBills 1.8 · BariStore-inspired iOS interface =====
   Matte grouped surfaces, clear hierarchy and transform-only motion.
   Avoid backdrop-filter: WKWebView otherwise repaints large regions on every frame. */
:root {
  --bg: #f2f2f7;
  --card: #ffffff;
  --label: #101116;
  --label2: #85858d;
  --label3: #a5a5ad;
  --sep: #dedee4;
  --fill: #e8e8ed;
  --r-xs: 10px;
  --r-sm: 13px;
  --r-md: 17px;
  --r-lg: 21px;
  --r-xl: 25px;
  --r-2xl: 28px;
  --glass-bg: #fff;
  --glass-bg-strong: #fff;
  --glass-border: #e4e4e9;
  --glass-highlight: transparent;
  --glass-shadow: none;
  --glass-inset: none;
  --glass-blur: none;
}
html.theme-dark {
  --bg: #0c0c10;
  --card: #1b1b20;
  --label: #f4f4f7;
  --label2: #9a9aa3;
  --label3: #777780;
  --sep: #303037;
  --fill: #26262d;
  --glass-bg: #1b1b20;
  --glass-bg-strong: #1b1b20;
  --glass-border: #303037;
}
@media (prefers-color-scheme: dark) {
  html.theme-system {
    --bg: #0c0c10;
    --card: #1b1b20;
    --label: #f4f4f7;
    --label2: #9a9aa3;
    --label3: #777780;
    --sep: #303037;
    --fill: #26262d;
    --glass-bg: #1b1b20;
    --glass-bg-strong: #1b1b20;
    --glass-border: #303037;
  }
}
html, body { background: var(--bg); color: var(--label); }
.page { background: var(--bg); }
.large-title { padding-top: calc(16px + var(--safe-t)); padding-bottom: 14px; }
.large-title h1 {
  font-size: 34px;
  line-height: 1.08;
  font-weight: 760;
  letter-spacing: -1.05px;
}
.large-sub { color: var(--label2); font-size: 13px; margin-top: 5px; }
.nav { background: var(--bg); }
.nav.scrolled { background: var(--bg); border-bottom-color: var(--sep); }

/* Matte cards: one clear surface, hairline separators, no glass layers. */
.glass, .glass-strong, .set-group, .group, .month-card, .mini-stat,
.hero, .sheet, .type-option, .form-section, .toast, .alert-box {
  -webkit-backdrop-filter: none !important;
  backdrop-filter: none !important;
  box-shadow: none !important;
}
.glass::before, .glass-strong::before { display: none !important; }
.group, .set-group {
  background: var(--card);
  border: 1px solid color-mix(in srgb, var(--sep) 62%, transparent);
  border-radius: 17px;
  overflow: hidden;
}
.set-group { border-color: var(--sep); }
.set-row + .set-row::before, .cell:not(.first)::before {
  background: var(--sep);
  height: 1px;
}
.section { margin-bottom: 20px; }
.section-header, .set-section-title {
  color: var(--label2);
  font-size: 12px;
  font-weight: 650;
  letter-spacing: .045em;
  padding-left: 4px;
  padding-bottom: 7px;
}
.search-input { border-radius: 12px; background: var(--fill); }
.search-input:focus { box-shadow: 0 0 0 1.5px var(--accent); }
.segmented { border-radius: 12px; background: var(--fill); }
.segmented button { border-radius: 9px; }
.seg-thumb { border-radius: 9px; box-shadow: 0 1px 2px rgba(0,0,0,.08); }
.chip {
  border: 0;
  background: var(--fill);
  color: var(--label2);
  height: 32px;
  padding: 0 14px;
  font-weight: 600;
}
.chip.active {
  background: var(--accent);
  color: #fff;
  box-shadow: none;
}
.period-chip { border-radius: 999px; }
.cell { min-height: 64px; padding-top: 11px; padding-bottom: 11px; }
.cell-icon { width: 42px; height: 42px; border-radius: 14px; }
.cell-title { font-weight: 590; letter-spacing: -.2px; }
.cell-amount { font-weight: 620; font-variant-numeric: tabular-nums; }
.day-header { background: var(--card); padding-top: 14px; }
.empty { padding-top: 64px; }

/* Balance is the visual anchor; supporting figures stay quiet and scannable. */
.hero {
  background: var(--accent);
  color: #fff;
  border: 0;
  border-radius: 22px;
  padding: 22px 20px 18px;
}
.hero-label, .hero-col-label { color: rgba(255,255,255,.76); }
.hero-balance { color: #fff !important; font-size: clamp(34px, 9vw, 43px); font-weight: 760; letter-spacing: -1.1px; }
.hero-col-value { color: #fff !important; font-weight: 650; }
.hero-col-value.green, .hero-col-value.red { color: #fff !important; }
.month-card, .mini-stat {
  background: var(--card);
  border: 1px solid color-mix(in srgb, var(--sep) 62%, transparent);
  border-radius: 16px;
}
.month-card { padding: 13px 12px; }
.month-card-label, .mini-stat-label { color: var(--label2); }
.month-card-value, .mini-stat-value { font-variant-numeric: tabular-nums; font-weight: 680; }

/* Dock: solid, lightweight and predictable in a-Shell's WebKit. */
.dock-wrap { padding-bottom: calc(12px + var(--safe-b)); }
.dock {
  background: var(--card) !important;
  border: 1px solid var(--sep);
  box-shadow: 0 3px 14px rgba(0,0,0,.08) !important;
}
html.theme-dark .dock { background: #1b1b20 !important; }
@media (prefers-color-scheme: dark) {
  html.theme-system .dock { background: #1b1b20 !important; }
}
.dock-thumb { box-shadow: none; }
.fab {
  box-shadow: none !important;
  border: 1px solid color-mix(in srgb, var(--accent) 70%, #000);
}
.fab-secondary { -webkit-backdrop-filter: none !important; backdrop-filter: none !important; }

/* Sheets and dialogs use solid surfaces instead of expensive translucent layers. */
.sheet {
  background: var(--card);
  border: 1px solid var(--sep);
  border-bottom: 0;
  border-radius: 24px 24px 0 0;
}
.sheet-nav { background: var(--card); border-bottom-color: var(--sep); }
.type-option, .form-section {
  background: var(--card);
  border: 1px solid var(--sep);
}
.type-option.income.active, .type-option.expend.active { box-shadow: inset 0 0 0 1px currentColor; }
.form-row + .form-row::before { background: var(--sep); }
.suggest span { background: var(--fill); color: var(--accent); }
.btn-block { border-radius: 14px; box-shadow: none; }
.toast {
  background: #242429;
  border: 1px solid rgba(255,255,255,.12);
}
.alert-box { background: var(--card); border: 1px solid var(--sep); }
.alert-mask { background: rgba(0,0,0,.38); }

/* Comfortable content width on iPad; avoid stretching phone layouts. */
@media (min-width: 768px) {
  html.device-ipad .page > .scroll, html.device-ipad .settings-page {
    max-width: 1080px;
    padding-left: 28px;
    padding-right: 28px;
  }
  html.device-ipad .large-title h1 { font-size: 40px; }
  html.device-ipad .home-grid { gap: 24px; }
  html.device-ipad .hero { padding: 28px; }
}
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    animation-duration: .01ms !important;
    animation-iteration-count: 1 !important;
    transition-duration: .01ms !important;
    scroll-behavior: auto !important;
  }
}


/* ===== YSBills 1.8.2 · iPhone full-screen layout refinement =====
   The native WKWebView now occupies the whole controller view. Collapse the
   empty pre-scroll nav row so the large title sits closer to the status bar.
   Keep the compact title row available after scrolling. */
@media (max-width: 767px) {
  html.device-phone .nav:not(.scrolled) .nav-bar {
    height: 0 !important;
    min-height: 0 !important;
    padding-top: 0 !important;
    padding-bottom: 0 !important;
    overflow: hidden;
  }
  html.device-phone .nav:not(.scrolled) .nav-title {
    display: none;
  }
  html.device-phone .nav .large-title {
    padding: 5px 20px 12px !important;
  }
  html.device-phone .nav .large-title h1 {
    font-size: 35px;
    line-height: 1.08;
    letter-spacing: -1px;
  }
  html.device-phone .large-sub {
    margin-top: 5px;
    font-size: 13px;
  }

  /* Make the fixed dock a distinct bottom control zone and reserve enough
     scroll area so the final bill rows can always be brought above it. */
  html.device-phone .scroll {
    padding-bottom: calc(154px + var(--safe-b)) !important;
  }
  html.device-phone .dock-wrap {
    padding-left: 16px !important;
    padding-right: 16px !important;
    padding-bottom: calc(12px + var(--safe-b)) !important;
    align-items: flex-end;
  }
  html.device-phone .dock {
    height: 60px;
    min-width: 168px;
    padding: 5px;
  }
  html.device-phone .dock-item {
    min-width: 72px;
    height: 50px;
  }
  html.device-phone .fab-stack {
    gap: 9px;
  }
  html.device-phone .fab-secondary {
    width: 46px;
    height: 46px;
  }
  html.device-phone .fab {
    width: 60px;
    height: 60px;
    font-size: 32px;
  }

  /* The exit control should not compete with the page title. */
  #ysb-native-exit {
    top: calc(env(safe-area-inset-top, 0px) + 18px);
    right: 18px;
    width: 34px;
    height: 34px;
    opacity: .88;
  }
}


/* ===== YSBills 1.8.3 · BariStore-style floating dock =====
   Fixed two-tab geometry, independently anchored action buttons, and a
   clear empty state. Dock position follows BariStore's safe-area rule:
   max(12px, bottom inset - 20px). */
@media (max-width: 767px) {
  html.device-phone .dock-wrap {
    position: fixed !important;
    left: 0 !important;
    right: 0 !important;
    bottom: max(12px, calc(env(safe-area-inset-bottom, 0px) - 20px)) !important;
    z-index: 500 !important;
    display: flex !important;
    flex-direction: row !important;
    align-items: flex-end !important;
    justify-content: space-between !important;
    gap: 12px !important;
    width: auto !important;
    padding: 0 14px !important;
    pointer-events: none !important;
    box-sizing: border-box !important;
    animation: none !important;
  }

  html.device-phone .dock {
    position: relative !important;
    display: flex !important;
    flex: 0 0 174px !important;
    width: 174px !important;
    min-width: 174px !important;
    max-width: 174px !important;
    height: 64px !important;
    padding: 6px 10px !important;
    gap: 6px !important;
    box-sizing: border-box !important;
    overflow: hidden !important;
    border-radius: 999px !important;
    background: rgba(255,255,255,.88) !important;
    border: 1px solid rgba(130,130,145,.22) !important;
    box-shadow: 0 8px 28px rgba(20,25,45,.13), inset 0 1px 0 rgba(255,255,255,.9) !important;
    -webkit-backdrop-filter: saturate(180%) blur(22px) !important;
    backdrop-filter: saturate(180%) blur(22px) !important;
    transform: translateZ(0);
  }

  html.device-phone.theme-dark .dock,
  html.theme-dark.device-phone .dock {
    background: rgba(35,35,40,.88) !important;
    border-color: rgba(255,255,255,.12) !important;
    box-shadow: 0 8px 28px rgba(0,0,0,.28) !important;
  }

  html.device-phone .dock-item {
    position: relative !important;
    z-index: 3 !important;
    display: flex !important;
    flex: 1 1 0 !important;
    width: 0 !important;
    min-width: 0 !important;
    max-width: none !important;
    height: 50px !important;
    padding: 3px 0 !important;
    margin: 0 !important;
    border: 0 !important;
    border-radius: 999px !important;
    background: transparent !important;
    align-items: center !important;
    justify-content: center !important;
    gap: 1px !important;
    font-size: 11px !important;
    line-height: 1.1 !important;
    white-space: nowrap !important;
    box-sizing: border-box !important;
  }

  html.device-phone .dock-thumb {
    position: absolute !important;
    z-index: 1 !important;
    top: 6px !important;
    left: 10px !important;
    width: calc((100% - 26px) / 2) !important;
    height: 50px !important;
    border-radius: 999px !important;
    background: rgba(0,122,255,.14) !important;
    box-shadow: inset 0 0 0 1px rgba(0,122,255,.08) !important;
    pointer-events: none !important;
    transition: transform .36s cubic-bezier(.22,1,.36,1), width .2s ease !important;
  }

  html.device-phone .dock-item.active {
    color: var(--accent) !important;
    font-weight: 650 !important;
  }
  html.device-phone .dock-item .dock-glyph,
  html.device-phone .dock-item .dock-glyph svg {
    width: 23px !important;
    height: 23px !important;
  }

  /* Actions are anchored independently from the tab bar, so they can never
     stretch the dock or become a mysterious third pill. */
  html.device-phone .fab-stack {
    position: relative !important;
    flex: 0 0 auto !important;
    display: flex !important;
    flex-direction: column !important;
    align-items: center !important;
    justify-content: flex-end !important;
    gap: 9px !important;
    margin: 0 !important;
    padding: 0 !important;
    background: transparent !important;
    border: 0 !important;
    box-shadow: none !important;
    pointer-events: auto !important;
    animation: none !important;
  }
  html.device-phone .fab-secondary {
    display: flex !important;
    flex: 0 0 44px !important;
    width: 44px !important;
    height: 44px !important;
    min-width: 44px !important;
    border-radius: 50% !important;
    background: rgba(255,255,255,.94) !important;
    border: 1px solid rgba(130,130,145,.18) !important;
    box-shadow: 0 4px 16px rgba(20,25,45,.10) !important;
  }
  html.device-phone .fab {
    display: flex !important;
    flex: 0 0 64px !important;
    width: 64px !important;
    height: 64px !important;
    min-width: 64px !important;
    border-radius: 50% !important;
    font-size: 34px !important;
    box-shadow: 0 5px 18px rgba(0,122,255,.24) !important;
  }

  /* The dash in the screenshot is actually the empty-state icon ("–"),
     not a third Dock item. Remove the tile on phones and keep the message
     visually separate from the floating controls. */
  html.device-phone .empty {
    padding: 28px 24px 190px !important;
    margin-top: 4px !important;
  }
  html.device-phone .empty-icon {
    display: none !important;
  }
  html.device-phone .empty-title {
    margin-top: 10px !important;
    font-size: 17px !important;
  }
  html.device-phone .empty-desc {
    margin-top: 5px !important;
  }

  /* Keep the last bill / empty state scrollable above the fixed Dock. */
  html.device-phone #scroll {
    padding-bottom: calc(220px + env(safe-area-inset-bottom, 0px)) !important;
    scroll-padding-bottom: calc(220px + env(safe-area-inset-bottom, 0px)) !important;
  }
}


/* ==========================================================================
   YSBills 1.8.4 · iOS 27 Liquid Glass Design System
   - Control layer (Dock, FAB, Scrolled Nav, Sheet Chrome, Toast, Exit Btn):
     Refined Liquid Glass with controllable frost/tint slider (--glass-level),
     brighter inner top specular highlight, and subtle darker rim edge.
   - Content layer (Bill lists, grouped cards, mini-stats, month strip):
     Clean matte grouped surfaces for maximum financial-data legibility and
     smooth scrolling performance in a-Shell WKWebView.
   ========================================================================== */
:root {
  --lg-alpha: 0.72;
  --lg-alpha-strong: 0.84;
  --lg-blur: 24px;
  --lg-sat: 190%;
  --lg-spec: 0.90;
  --lg-edge: rgba(15, 23, 42, 0.11);
  --lg-edge-inner: rgba(15, 23, 42, 0.06);
  --lg-shadow: 0 10px 30px rgba(15, 23, 42, 0.11), 0 2px 8px rgba(15, 23, 42, 0.05);
  --lg-bg-rgb: 255, 255, 255;
  --lg-tint-bg: color-mix(in srgb, var(--accent) 14%, transparent);
  --lg-tint-edge: color-mix(in srgb, var(--accent) 20%, transparent);

  /* Refined iOS 27 concentric radii */
  --r-xs: 11px;
  --r-sm: 14px;
  --r-md: 18px;
  --r-lg: 22px;
  --r-xl: 26px;
  --r-2xl: 32px;
  --r-pill: 999px;

  /* Light canvas & crisp grouped surfaces */
  --bg: #f3f4f8;
  --card: #ffffff;
  --label: #0f1117;
  --label2: rgba(45, 48, 60, 0.62);
  --label3: rgba(45, 48, 60, 0.34);
  --sep: rgba(15, 23, 42, 0.09);
  --fill: rgba(120, 124, 140, 0.13);
}

html.theme-dark, html.theme-dark:root {
  --lg-bg-rgb: 36, 38, 46;
  --lg-spec: 0.22;
  --lg-edge: rgba(255, 255, 255, 0.16);
  --lg-edge-inner: rgba(0, 0, 0, 0.35);
  --lg-shadow: 0 12px 34px rgba(0, 0, 0, 0.42), 0 2px 8px rgba(0, 0, 0, 0.26);
  --lg-tint-bg: color-mix(in srgb, var(--accent) 26%, transparent);
  --lg-tint-edge: color-mix(in srgb, var(--accent) 34%, transparent);

  --bg: #08090d;
  --card: #16181f;
  --label: #f5f6fa;
  --label2: rgba(235, 237, 245, 0.62);
  --label3: rgba(235, 237, 245, 0.34);
  --sep: rgba(255, 255, 255, 0.09);
  --fill: rgba(120, 124, 140, 0.24);
}

@media (prefers-color-scheme: dark) {
  html.theme-system, html.theme-system:root {
    --lg-bg-rgb: 36, 38, 46;
    --lg-spec: 0.22;
    --lg-edge: rgba(255, 255, 255, 0.16);
    --lg-edge-inner: rgba(0, 0, 0, 0.35);
    --lg-shadow: 0 12px 34px rgba(0, 0, 0, 0.42), 0 2px 8px rgba(0, 0, 0, 0.26);
    --lg-tint-bg: color-mix(in srgb, var(--accent) 26%, transparent);
    --lg-tint-edge: color-mix(in srgb, var(--accent) 34%, transparent);

    --bg: #08090d;
    --card: #16181f;
    --label: #f5f6fa;
    --label2: rgba(235, 237, 245, 0.62);
    --label3: rgba(235, 237, 245, 0.34);
    --sep: rgba(255, 255, 255, 0.09);
    --fill: rgba(120, 124, 140, 0.24);
  }
}

/* Uniform iOS 27 scroll-edge navigation bar */
.nav {
  background: var(--bg);
  border-bottom: 0.5px solid transparent;
  transition: background 0.22s var(--ease-out), border-color 0.22s var(--ease-out);
}
.nav.scrolled {
  background: rgba(var(--lg-bg-rgb), var(--lg-alpha-strong)) !important;
  -webkit-backdrop-filter: saturate(var(--lg-sat)) blur(var(--lg-blur)) !important;
  backdrop-filter: saturate(var(--lg-sat)) blur(var(--lg-blur)) !important;
  border-bottom: 0.5px solid var(--lg-edge) !important;
}
.nav-title {
  font-size: 16px;
  font-weight: 650;
  letter-spacing: -0.28px;
}
.large-title h1 {
  font-weight: 760;
  letter-spacing: -0.9px;
}

/* iOS 27 Hero Balance Card — luminous accent surface with soft specular rim */
.hero {
  background:
    radial-gradient(120% 90% at 88% -10%, rgba(255, 255, 255, 0.28) 0%, transparent 55%),
    radial-gradient(80% 70% at 10% 110%, rgba(0, 0, 0, 0.14) 0%, transparent 60%),
    linear-gradient(155deg, color-mix(in srgb, var(--accent-light) 38%, var(--accent)) 0%, var(--accent) 52%, color-mix(in srgb, var(--accent) 84%, #0b1020) 100%) !important;
  border-radius: var(--r-xl) !important;
  border: 0.5px solid rgba(255, 255, 255, 0.26) !important;
  box-shadow:
    0 12px 32px color-mix(in srgb, var(--accent) 26%, transparent),
    inset 0 1px 0 rgba(255, 255, 255, 0.36),
    inset 0 -1px 0 rgba(0, 0, 0, 0.12) !important;
  padding: 24px 20px 18px !important;
  position: relative;
  overflow: hidden;
}
.hero::before {
  display: block !important;
  content: "";
  position: absolute;
  inset: 0;
  border-radius: inherit;
  pointer-events: none;
  background: linear-gradient(165deg, rgba(255,255,255,0.22) 0%, transparent 38%);
  opacity: 0.85;
}
.hero::after {
  display: none !important;
}
.hero-label {
  font-size: 13px;
  font-weight: 500;
  color: rgba(255, 255, 255, 0.82) !important;
  letter-spacing: 0.01em;
}
.hero-balance {
  color: #ffffff !important;
  font-weight: 760;
  letter-spacing: -1.1px;
  text-shadow: 0 2px 10px rgba(0, 0, 0, 0.10);
}
.hero-row {
  border-top: 0.5px solid rgba(255, 255, 255, 0.24) !important;
}
.hero-col + .hero-col {
  border-left: 0.5px solid rgba(255, 255, 255, 0.24) !important;
}
.hero-col-label {
  color: rgba(255, 255, 255, 0.78) !important;
}
.hero-col-value {
  color: #ffffff !important;
  font-weight: 660;
}

/* Content Layer: Crisp matte grouped surfaces (no heavy stacked blur) */
.month-card, .mini-stat {
  background: var(--card) !important;
  border: 0.5px solid var(--sep) !important;
  border-radius: var(--r-lg) !important;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03) !important;
}
.group, .set-group {
  background: var(--card) !important;
  border: 0.5px solid var(--sep) !important;
  border-radius: var(--r-lg) !important;
  box-shadow: 0 1px 3px rgba(15, 23, 42, 0.03) !important;
}
.cell:not(.first)::before,
.set-row + .set-row::before {
  height: 0.5px !important;
  background: var(--sep) !important;
}
.cell-icon {
  border-radius: 13px !important;
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.28);
}
.cell-delete {
  width: 28px;
  height: 28px;
  background: var(--fill);
  color: var(--red);
}
.set-icon {
  border-radius: 10px !important;
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.28);
}

/* Search, segmented control, chips — clean rounded iOS 27 controls */
.search-input {
  height: 40px !important;
  border-radius: var(--r-pill) !important;
  background: var(--fill) !important;
  border: 0.5px solid transparent;
  padding: 0 14px 0 36px !important;
}
.search-input:focus {
  background: var(--card) !important;
  border-color: var(--accent) !important;
  box-shadow: 0 0 0 3px var(--lg-tint-bg) !important;
}
.segmented {
  border-radius: var(--r-pill) !important;
  padding: 3px !important;
  background: var(--fill) !important;
}
.segmented button {
  border-radius: var(--r-pill) !important;
  font-weight: 560;
}
.seg-thumb {
  border-radius: var(--r-pill) !important;
  background: var(--card) !important;
  box-shadow: 0 1px 4px rgba(15, 23, 42, 0.10), inset 0 0.5px 0 rgba(255,255,255,0.6) !important;
}
.period-chip, .chip, .opt-chip {
  border-radius: var(--r-pill) !important;
}

/* Refined iOS 27 Toggle Switch */
.switch-slider {
  background: var(--fill) !important;
  border: 0.5px solid var(--sep);
}
.switch input:checked + .switch-slider {
  background: var(--green) !important;
  border-color: transparent;
}
.switch-slider::before {
  box-shadow: 0 2px 5px rgba(0, 0, 0, 0.18), 0 0.5px 1px rgba(0, 0, 0, 0.08) !important;
}

/* ==========================================================================
   Floating Control Layer — iOS 27 Liquid Glass Dock & Action Buttons
   ========================================================================== */
.dock {
  background: rgba(var(--lg-bg-rgb), var(--lg-alpha)) !important;
  border: 0.5px solid var(--lg-edge) !important;
  border-radius: var(--r-pill) !important;
  box-shadow:
    var(--lg-shadow),
    inset 0 1px 0.5px rgba(255, 255, 255, var(--lg-spec)),
    inset 0 -0.5px 0 var(--lg-edge-inner) !important;
  -webkit-backdrop-filter: saturate(var(--lg-sat)) blur(var(--lg-blur)) !important;
  backdrop-filter: saturate(var(--lg-sat)) blur(var(--lg-blur)) !important;
}
.dock-thumb {
  background: var(--lg-tint-bg) !important;
  box-shadow:
    inset 0 0 0 0.5px var(--lg-tint-edge),
    inset 0 1px 0 rgba(255, 255, 255, calc(var(--lg-spec) * 0.45)) !important;
}
.dock-item {
  border-radius: var(--r-pill) !important;
}
.dock-item.active {
  color: var(--accent) !important;
}
.dock-item .dock-glyph svg {
  stroke-width: 1.95;
}

.fab-secondary {
  background: rgba(var(--lg-bg-rgb), var(--lg-alpha)) !important;
  border: 0.5px solid var(--lg-edge) !important;
  color: var(--accent) !important;
  box-shadow:
    var(--lg-shadow),
    inset 0 1px 0.5px rgba(255, 255, 255, var(--lg-spec)),
    inset 0 -0.5px 0 var(--lg-edge-inner) !important;
  -webkit-backdrop-filter: saturate(var(--lg-sat)) blur(var(--lg-blur)) !important;
  backdrop-filter: saturate(var(--lg-sat)) blur(var(--lg-blur)) !important;
}
.fab {
  background:
    radial-gradient(90% 90% at 30% 15%, rgba(255, 255, 255, 0.36) 0%, transparent 55%),
    linear-gradient(160deg, var(--accent-light) 0%, var(--accent-mid) 44%, var(--accent) 100%) !important;
  border: 0.5px solid rgba(255, 255, 255, 0.38) !important;
  box-shadow:
    0 10px 26px color-mix(in srgb, var(--accent) 34%, transparent),
    inset 0 1px 0.5px rgba(255, 255, 255, 0.55),
    inset 0 -1px 0 rgba(0, 0, 0, 0.14) !important;
}

/* Sheets — iOS 27 rounded modal with crisp Liquid Glass header */
.sheet {
  background: var(--bg) !important;
  border: 0.5px solid var(--lg-edge) !important;
  border-bottom: 0 !important;
  border-radius: var(--r-2xl) var(--r-2xl) 0 0 !important;
  box-shadow: 0 -12px 44px rgba(0, 0, 0, 0.16) !important;
}
.sheet-nav {
  background: rgba(var(--lg-bg-rgb), var(--lg-alpha-strong)) !important;
  -webkit-backdrop-filter: saturate(var(--lg-sat)) blur(var(--lg-blur)) !important;
  backdrop-filter: saturate(var(--lg-sat)) blur(var(--lg-blur)) !important;
  border-bottom: 0.5px solid var(--sep) !important;
}
.sheet-nav .nav-btn.cancel {
  background: var(--fill) !important;
  border: 0.5px solid var(--sep) !important;
}
.sheet-nav .nav-btn.done {
  box-shadow: 0 3px 12px var(--accent-glow), inset 0 1px 0 rgba(255,255,255,0.32) !important;
}
.type-option, .form-section {
  background: var(--card) !important;
  border: 0.5px solid var(--sep) !important;
  border-radius: var(--r-lg) !important;
}
.btn-block {
  border-radius: var(--r-pill) !important;
  box-shadow: 0 4px 16px color-mix(in srgb, var(--accent) 24%, transparent), inset 0 1px 0 rgba(255,255,255,0.28) !important;
}

/* Toast & Alert */
.toast {
  background: rgba(24, 26, 34, var(--lg-alpha-strong)) !important;
  border: 0.5px solid rgba(255, 255, 255, 0.18) !important;
  border-radius: var(--r-pill) !important;
  -webkit-backdrop-filter: saturate(var(--lg-sat)) blur(var(--lg-blur)) !important;
  backdrop-filter: saturate(var(--lg-sat)) blur(var(--lg-blur)) !important;
  box-shadow: 0 12px 32px rgba(0, 0, 0, 0.24), inset 0 1px 0 rgba(255,255,255,0.16) !important;
}
.alert-box {
  background: rgba(var(--lg-bg-rgb), 0.92) !important;
  border: 0.5px solid var(--lg-edge) !important;
  border-radius: var(--r-xl) !important;
  -webkit-backdrop-filter: saturate(var(--lg-sat)) blur(var(--lg-blur)) !important;
  backdrop-filter: saturate(var(--lg-sat)) blur(var(--lg-blur)) !important;
  box-shadow: 0 18px 48px rgba(0, 0, 0, 0.22), inset 0 1px 0 rgba(255,255,255,var(--lg-spec)) !important;
}

/* iOS 27 Liquid Glass Slider in Settings > Appearance */
.glass-slider-wrap {
  width: 100%;
  padding: 2px 0 6px;
}
.glass-slider-labels {
  display: flex;
  justify-content: space-between;
  font-size: 12px;
  font-weight: 550;
  color: var(--label2);
  margin-bottom: 10px;
}
.glass-slider {
  -webkit-appearance: none;
  appearance: none;
  width: 100%;
  height: 8px;
  border-radius: var(--r-pill);
  background: linear-gradient(90deg, color-mix(in srgb, var(--accent) 18%, var(--fill)) 0%, var(--accent) 100%);
  outline: none;
  cursor: pointer;
}
.glass-slider::-webkit-slider-thumb {
  -webkit-appearance: none;
  appearance: none;
  width: 28px;
  height: 22px;
  border-radius: var(--r-pill);
  background: #ffffff;
  border: 0.5px solid rgba(15, 23, 42, 0.14);
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.18), inset 0 1px 0 #ffffff;
  cursor: pointer;
  transition: transform 0.15s var(--spring);
}
.glass-slider::-webkit-slider-thumb:active {
  transform: scale(1.08);
}
.glass-preview-bar {
  margin-top: 12px;
  padding: 10px 14px;
  border-radius: var(--r-pill);
  background: rgba(var(--lg-bg-rgb), var(--lg-alpha));
  border: 0.5px solid var(--lg-edge);
  box-shadow:
    0 4px 16px rgba(15, 23, 42, 0.08),
    inset 0 1px 0.5px rgba(255, 255, 255, var(--lg-spec)),
    inset 0 -0.5px 0 var(--lg-edge-inner);
  -webkit-backdrop-filter: saturate(var(--lg-sat)) blur(var(--lg-blur));
  backdrop-filter: saturate(var(--lg-sat)) blur(var(--lg-blur));
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 13px;
  color: var(--label);
}
.glass-preview-pill {
  padding: 4px 10px;
  border-radius: var(--r-pill);
  background: var(--lg-tint-bg);
  color: var(--accent);
  font-weight: 600;
  font-size: 12px;
}

/* Native exit button matches iOS 27 Liquid Glass */
#ysb-native-exit {
  background: rgba(var(--lg-bg-rgb), var(--lg-alpha)) !important;
  border: 0.5px solid var(--lg-edge) !important;
  box-shadow:
    0 4px 14px rgba(15, 23, 42, 0.10),
    inset 0 1px 0.5px rgba(255, 255, 255, var(--lg-spec)) !important;
  -webkit-backdrop-filter: saturate(var(--lg-sat)) blur(var(--lg-blur)) !important;
  backdrop-filter: saturate(var(--lg-sat)) blur(var(--lg-blur)) !important;
}

/* Accessibility: Reduce Transparency override (separate from slider per iOS 27 HIG) */
@media (prefers-reduced-transparency: reduce) {
  .dock, .fab-secondary, .nav.scrolled, .sheet-nav, .toast, .alert-box,
  .glass-preview-bar, #ysb-native-exit {
    background: var(--card) !important;
    -webkit-backdrop-filter: none !important;
    backdrop-filter: none !important;
    border-color: var(--sep) !important;
  }
  .toast {
    background: #1f222a !important;
  }
}

/* Phone-specific Dock geometry matched to iOS 27 Photos app */
@media (max-width: 767px) {
  html.device-phone .dock-wrap {
    bottom: max(22px, calc(env(safe-area-inset-bottom, 0px) - 10px)) !important;
    padding: 0 20px !important;
    gap: 16px !important;
    align-items: flex-end !important;
    justify-content: space-between !important;
  }
  html.device-phone .dock {
    flex: 0 0 clamp(202px, 53vw, 232px) !important;
    width: clamp(202px, 53vw, 232px) !important;
    min-width: clamp(202px, 53vw, 232px) !important;
    max-width: clamp(202px, 53vw, 232px) !important;
    height: 62px !important;
    padding: 4px !important;
    gap: 0 !important;
    background: rgba(var(--lg-bg-rgb), var(--lg-alpha)) !important;
    border: 0.5px solid var(--lg-edge) !important;
    box-shadow:
      var(--lg-shadow),
      inset 0 1px 0.5px rgba(255, 255, 255, var(--lg-spec)),
      inset 0 -0.5px 0 var(--lg-edge-inner) !important;
    -webkit-backdrop-filter: saturate(var(--lg-sat)) blur(var(--lg-blur)) !important;
    backdrop-filter: saturate(var(--lg-sat)) blur(var(--lg-blur)) !important;
  }
  html.device-phone.theme-dark .dock,
  html.theme-dark.device-phone .dock {
    background: rgba(var(--lg-bg-rgb), var(--lg-alpha)) !important;
    border-color: var(--lg-edge) !important;
  }
  html.device-phone .dock-item {
    height: 54px !important;
    padding: 2px 0 !important;
    gap: 2px !important;
    font-size: 10.5px !important;
    font-weight: 600 !important;
  }
  html.device-phone .dock-item .dock-glyph,
  html.device-phone .dock-item .dock-glyph svg {
    width: 24px !important;
    height: 24px !important;
  }
  html.device-phone .dock-thumb {
    top: 4px !important;
    left: 4px !important;
    width: calc((100% - 8px) / 2) !important;
    height: 54px !important;
    background: rgba(120, 124, 140, 0.13) !important;
    box-shadow:
      inset 0 0 0 0.5px rgba(15, 23, 42, 0.04),
      inset 0 1px 0 rgba(255, 255, 255, calc(var(--lg-spec) * 0.45)) !important;
  }
  html.device-phone.theme-dark .dock-thumb,
  html.theme-dark.device-phone .dock-thumb {
    background: rgba(255, 255, 255, 0.16) !important;
    box-shadow:
      inset 0 0 0 0.5px rgba(255, 255, 255, 0.10),
      inset 0 1px 0 rgba(255, 255, 255, 0.18) !important;
  }
  html.device-phone .fab-stack {
    gap: 12px !important;
  }
  html.device-phone .fab-secondary {
    flex: 0 0 42px !important;
    width: 42px !important;
    height: 42px !important;
    min-width: 42px !important;
    background: rgba(var(--lg-bg-rgb), var(--lg-alpha)) !important;
    border: 0.5px solid var(--lg-edge) !important;
    box-shadow:
      var(--lg-shadow),
      inset 0 1px 0.5px rgba(255, 255, 255, var(--lg-spec)) !important;
  }
  html.device-phone .fab {
    flex: 0 0 62px !important;
    width: 62px !important;
    height: 62px !important;
    min-width: 62px !important;
    font-size: 32px !important;
    box-shadow:
      0 8px 24px color-mix(in srgb, var(--accent) 32%, transparent),
      inset 0 1px 0.5px rgba(255, 255, 255, 0.55) !important;
  }
  html.device-phone #scroll {
    padding-bottom: calc(236px + env(safe-area-inset-bottom, 0px)) !important;
    scroll-padding-bottom: calc(236px + env(safe-area-inset-bottom, 0px)) !important;
  }
}
@media (max-width: 767px) and (prefers-color-scheme: dark) {
  html.device-phone.theme-system .dock-thumb {
    background: rgba(255, 255, 255, 0.16) !important;
    box-shadow:
      inset 0 0 0 0.5px rgba(255, 255, 255, 0.10),
      inset 0 1px 0 rgba(255, 255, 255, 0.18) !important;
  }
}


/* When a modal sheet is open: hide native exit button & floating dock so
   neither overlaps the sheet's "完成" button or bottom "保存记录" button. */
body.sheet-open #ysb-native-exit {
  opacity: 0 !important;
  pointer-events: none !important;
  transform: scale(0.84) !important;
}
body.sheet-open .dock-wrap {
  opacity: 0 !important;
  pointer-events: none !important;
  transform: translateY(18px) !important;
  transition: opacity 0.18s ease, transform 0.24s var(--spring-dock) !important;
}
.sheet {
  max-height: calc(100vh - env(safe-area-inset-top, 0px) - 52px) !important;
  z-index: 600 !important;
}
.sheet-mask {
  z-index: 599 !important;
}

/* iPad centered sheet radius */
@media (min-width: 768px) {
  html.device-ipad .sheet {
    border-radius: var(--r-xl) !important;
    border: 0.5px solid var(--lg-edge) !important;
  }
}


/* ==========================================================================
   YSBills · Silky-Smooth iOS 27 Motion System
   GPU-composited transform + opacity only, interruptible spring curves,
   liquid capsule thumb glide, and modal depth scaling.
   ========================================================================== */
:root {
  --ios-spring: cubic-bezier(0.19, 1, 0.22, 1);
  --ios-spring-soft: cubic-bezier(0.22, 1, 0.36, 1);
  --ios-spring-pop: cubic-bezier(0.34, 1.42, 0.56, 1);
  --ios-sheet-curve: cubic-bezier(0.16, 1, 0.3, 1);
}

/* Smooth page background depth when a modal sheet opens (classic iOS depth) */
.page {
  transform-origin: center top;
  transition:
    transform 0.48s var(--ios-sheet-curve),
    border-radius 0.48s var(--ios-sheet-curve),
    filter 0.36s var(--ios-spring-soft);
  backface-visibility: hidden;
  -webkit-backface-visibility: hidden;
}
body.sheet-open .page.active {
  transform: scale(0.955) translate3d(0, 6px, 0);
  border-radius: 26px;
  overflow: hidden;
}

/* Silky directional page transitions (Home <-> Settings) */
@keyframes pageInRight {
  from { opacity: 0; transform: translate3d(28px, 0, 0) scale(0.985); }
  to   { opacity: 1; transform: translate3d(0, 0, 0) scale(1); }
}
@keyframes pageInLeft {
  from { opacity: 0; transform: translate3d(-28px, 0, 0) scale(0.985); }
  to   { opacity: 1; transform: translate3d(0, 0, 0) scale(1); }
}
@keyframes pageOutLeft {
  from { opacity: 1; transform: translate3d(0, 0, 0) scale(1); }
  to   { opacity: 0; transform: translate3d(-20px, 0, 0) scale(0.985); }
}
@keyframes pageOutRight {
  from { opacity: 1; transform: translate3d(0, 0, 0) scale(1); }
  to   { opacity: 0; transform: translate3d(20px, 0, 0) scale(0.985); }
}
.page.enter-right { animation: pageInRight 0.42s var(--ios-spring) both !important; }
.page.enter-left  { animation: pageInLeft  0.42s var(--ios-spring) both !important; }
.page.leave-left  { animation: pageOutLeft 0.24s var(--ios-spring-soft) both !important; }
.page.leave-right { animation: pageOutRight 0.24s var(--ios-spring-soft) both !important; }

/* Settings subpage bidirectional push/pop motion */
@keyframes setPushIn {
  from { opacity: 0; transform: translate3d(26px, 0, 0); }
  to   { opacity: 1; transform: translate3d(0, 0, 0); }
}
@keyframes setPopIn {
  from { opacity: 0; transform: translate3d(-26px, 0, 0); }
  to   { opacity: 1; transform: translate3d(0, 0, 0); }
}
.set-subpage.active {
  animation: setPushIn 0.36s var(--ios-spring) both !important;
}
.set-subpage.active.pop-back {
  animation: setPopIn 0.36s var(--ios-spring) both !important;
}

/* Smooth Dock glide & liquid capsule thumb */
.dock-wrap {
  transition:
    opacity 0.26s var(--ios-spring-soft),
    transform 0.42s var(--ios-spring) !important;
  will-change: transform, opacity;
}
.dock-thumb {
  transition:
    transform 0.46s var(--ios-spring),
    width 0.36s var(--ios-spring) !important;
  will-change: transform, width;
}
.dock-item {
  transition:
    color 0.28s var(--ios-spring-soft),
    transform 0.26s var(--ios-spring-pop) !important;
}
.dock-item:active {
  transform: scale(0.92) translateZ(0) !important;
  transition: transform 0.09s ease-out !important;
}
.dock-item .dock-glyph {
  transition: transform 0.38s var(--ios-spring-pop) !important;
}
.dock-item.active .dock-glyph {
  transform: scale(1.1) translate3d(0, -1px, 0) !important;
}

/* FAB tactile spring press */
.fab, .fab-secondary {
  transition:
    transform 0.32s var(--ios-spring-pop),
    opacity 0.22s ease !important;
  will-change: transform;
}
.fab:active {
  transform: scale(0.89) translateZ(0) !important;
  transition: transform 0.09s ease-out !important;
}
.fab-secondary:active {
  transform: scale(0.89) translateZ(0) !important;
  transition: transform 0.09s ease-out !important;
}

/* Silky Modal Sheet open/close with staggered inner reveal */
.sheet-mask {
  transition: opacity 0.34s var(--ios-spring-soft) !important;
  will-change: opacity;
}
.sheet {
  transition:
    transform 0.48s var(--ios-sheet-curve),
    opacity 0.28s var(--ios-spring-soft) !important;
  will-change: transform, opacity;
}
.sheet .sheet-body > * {
  transition: opacity 0.34s var(--ios-spring-soft), transform 0.4s var(--ios-spring);
}
.sheet:not(.show) .sheet-body > * {
  opacity: 0;
  transform: translate3d(0, 12px, 0);
}
.sheet.show .sheet-body > *:nth-child(1) { transition-delay: 0.04s; }
.sheet.show .sheet-body > *:nth-child(2) { transition-delay: 0.08s; }
.sheet.show .sheet-body > *:nth-child(3) { transition-delay: 0.12s; }
.sheet.show .sheet-body > *:nth-child(4) { transition-delay: 0.16s; }

/* Segmented thumb, chips, cards, list rows — responsive spring feedback */
.seg-thumb {
  transition: transform 0.38s var(--ios-spring) !important;
  will-change: transform;
}
.chip, .period-chip, .opt-chip, .type-option, .btn-block, .month-card, .mini-stat {
  transition:
    transform 0.26s var(--ios-spring-pop),
    background-color 0.22s var(--ios-spring-soft),
    color 0.22s var(--ios-spring-soft),
    opacity 0.2s ease !important;
}
.chip:active, .period-chip:active, .opt-chip:active, .type-option:active, .btn-block:active {
  transform: scale(0.94) !important;
  transition: transform 0.08s ease-out !important;
}
.cell {
  transition:
    background-color 0.16s ease,
    transform 0.24s var(--ios-spring-soft) !important;
}
.cell:active {
  transform: scale(0.988) !important;
  transition: transform 0.08s ease-out !important;
}
.set-row {
  transition:
    background-color 0.16s ease,
    transform 0.24s var(--ios-spring-soft) !important;
}
.set-row:active {
  transform: scale(0.986) !important;
  transition: transform 0.08s ease-out !important;
}

/* Smooth switch thumb glide */
.switch-slider {
  transition: background-color 0.26s var(--ios-spring-soft) !important;
}
.switch-slider::before {
  transition: transform 0.32s var(--ios-spring-pop) !important;
}

/* Smooth hero & cards entrance */
@keyframes fadeUp {
  from { opacity: 0; transform: translate3d(0, 14px, 0); }
  to   { opacity: 1; transform: translate3d(0, 0, 0); }
}
@keyframes scaleIn {
  from { opacity: 0; transform: translate3d(0, 8px, 0) scale(0.96); }
  to   { opacity: 1; transform: translate3d(0, 0, 0) scale(1); }
}
.hero {
  animation: scaleIn 0.52s var(--ios-spring) both !important;
  will-change: transform, opacity;
}
.month-strip {
  animation: fadeUp 0.48s 0.05s var(--ios-spring) both !important;
}
.mini-stats {
  animation: fadeUp 0.48s 0.09s var(--ios-spring) both !important;
}
.section {
  animation: fadeUp 0.48s 0.12s var(--ios-spring) both !important;
}

/* Smooth Alert & Toast */
.toast {
  transition:
    opacity 0.26s var(--ios-spring-soft),
    transform 0.38s var(--ios-spring-pop) !important;
  will-change: transform, opacity;
}
.alert-box {
  transition:
    transform 0.34s var(--ios-spring-pop),
    opacity 0.22s var(--ios-spring-soft) !important;
  will-change: transform, opacity;
}

/* Native exit button smooth fade */
#ysb-native-exit {
  transition:
    opacity 0.24s var(--ios-spring-soft),
    transform 0.28s var(--ios-spring-pop) !important;
}


/* ==========================================================================
   YSBills · Optimized '记一笔' Sheet Presentation (60/120fps WKWebView)
   - Fast spring arrival (0.42s) and crisp dismiss (0.28s)
   - Pure transform/opacity on background page (no expensive filter animation)
   - Tight, snappy inner stagger + authentic iOS grabber indicator
   ========================================================================== */
.page {
  transition:
    transform 0.42s cubic-bezier(0.22, 1, 0.36, 1),
    border-radius 0.38s cubic-bezier(0.22, 1, 0.36, 1) !important;
  will-change: transform;
}
body.sheet-open .page.active {
  transform: scale(0.962) translate3d(0, 8px, 0) !important;
  border-radius: 26px !important;
  overflow: hidden;
}

.sheet-mask {
  opacity: 0;
  transition: opacity 0.28s cubic-bezier(0.22, 1, 0.36, 1) !important;
  will-change: opacity;
}
.sheet-mask.show {
  opacity: 1;
}

/* Sheet dismiss (default state): crisp & fast */
.sheet {
  transform: translate3d(0, 100%, 0) !important;
  opacity: 1 !important;
  transition: transform 0.28s cubic-bezier(0.32, 0.72, 0, 1) !important;
  will-change: transform;
  contain: layout style;
}
/* Sheet present: silky iOS decelerating spring */
.sheet.show {
  transform: translate3d(0, 0, 0) !important;
  transition: transform 0.42s cubic-bezier(0.18, 1, 0.28, 1) !important;
}

/* iPad centered modal pop with subtle scale spring */
@media (min-width: 768px) {
  html.device-ipad .sheet {
    transform: translate3d(-50%, -46%, 0) scale(0.95) !important;
    opacity: 0 !important;
    transition:
      transform 0.24s cubic-bezier(0.32, 0.72, 0, 1),
      opacity 0.2s ease !important;
  }
  html.device-ipad .sheet.show {
    transform: translate3d(-50%, -50%, 0) scale(1) !important;
    opacity: 1 !important;
    transition:
      transform 0.38s cubic-bezier(0.18, 1, 0.28, 1),
      opacity 0.26s ease !important;
  }
}

/* Subtle iOS grabber bar above sheet title */
.sheet-nav::before {
  content: "";
  position: absolute;
  top: 6px;
  left: 50%;
  transform: translateX(-50%);
  width: 36px;
  height: 4px;
  border-radius: 999px;
  background: var(--label3);
  opacity: 0.7;
  pointer-events: none;
}
.sheet-nav {
  position: relative;
  padding-top: 12px !important;
  height: 62px !important;
}

/* Tight, non-sluggish inner stagger so form feels instantly ready */
.sheet .sheet-body > * {
  transition:
    opacity 0.24s cubic-bezier(0.22, 1, 0.36, 1),
    transform 0.32s cubic-bezier(0.18, 1, 0.28, 1) !important;
  will-change: transform, opacity;
}
.sheet:not(.show) .sheet-body > * {
  opacity: 0;
  transform: translate3d(0, 8px, 0);
  transition-delay: 0s !important;
}
.sheet.show .sheet-body > * {
  opacity: 1;
  transform: translate3d(0, 0, 0);
}
.sheet.show .sheet-body > *:nth-child(1) { transition-delay: 0.02s !important; }
.sheet.show .sheet-body > *:nth-child(2) { transition-delay: 0.05s !important; }
.sheet.show .sheet-body > *:nth-child(3) { transition-delay: 0.08s !important; }
.sheet.show .sheet-body > *:nth-child(4) { transition-delay: 0.10s !important; }


/* ==========================================================================
   YSBills · Apple Music 'Now Playing' Sheet Transition
   Why this hits native 60/120fps in a-Shell WKWebView:
   1. Unified physical card: NO per-child opacity/transform stagger delays.
   2. Zero live blur / border-radius rasterization on large scrolling layers
      during motion (uses pure GPU transform + opacity compositing only).
   3. Signature Apple Music damped spring curve: fast lift, long silky settle.
   4. Supports interactive swipe-down-to-dismiss on the grabber header.
   ========================================================================== */
:root {
  /* Balanced cubic-bezier fallback for older WebKit builds */
  --am-open: cubic-bezier(0.28, 0.84, 0.30, 1.00);
  --am-close: cubic-bezier(0.36, 0.08, 0.62, 1.00);
  --am-open-dur: 0.46s;
  --am-close-dur: 0.34s;
}
@supports (transition-timing-function: linear(0, 1)) {
  :root {
    /* True iOS physical damped spring (zeta=0.90 open, zeta=0.99 close) */
    --am-open: linear(0.0000, 0.0455, 0.1495, 0.2770, 0.4068, 0.5272, 0.6324, 0.7205, 0.7921, 0.8485, 0.8921, 0.9249, 0.9491, 0.9666, 0.9790, 0.9875, 0.9932, 0.9969, 1.0000);
    --am-close: linear(0.0000, 0.0589, 0.1845, 0.3277, 0.4642, 0.5833, 0.6819, 0.7607, 0.8221, 0.8691, 0.9045, 0.9309, 0.9503, 0.9644, 1.0000);
  }
}

/* Background page: pure GPU transform ONLY (never animate border-radius or filter) */
.page {
  transform: scale(1) translate3d(0, 0, 0);
  transform-origin: center top;
  transition: transform var(--am-open-dur) var(--am-open) !important;
  will-change: transform;
  -webkit-backface-visibility: hidden;
  backface-visibility: hidden;
}
body.sheet-open .page.active {
  transform: scale(0.93) translate3d(0, 12px, 0) !important;
  border-radius: 0 !important;
  overflow: hidden;
}
body.sheet-closing .page.active {
  transition: transform var(--am-close-dur) var(--am-close) !important;
}

/* Dimming scrim synced to the exact same spring duration */
.sheet-mask {
  background: rgba(0, 0, 0, 0.42) !important;
  opacity: 0;
  transition: opacity var(--am-close-dur) cubic-bezier(0.4, 0, 0.2, 1) !important;
  will-change: opacity;
}
.sheet-mask.show {
  opacity: 1;
  transition: opacity var(--am-open-dur) cubic-bezier(0.25, 0.1, 0.25, 1) !important;
}

/* The Sheet itself: one single unified compositor layer */
.sheet {
  transform: translate3d(0, 102%, 0) !important;
  opacity: 1 !important;
  border-radius: 30px 30px 0 0 !important;
  background: var(--bg) !important;
  -webkit-backdrop-filter: none !important;
  backdrop-filter: none !important;
  box-shadow: 0 -10px 38px rgba(0, 0, 0, 0.18) !important;
  transition: transform var(--am-close-dur) var(--am-close) !important;
  will-change: transform;
  -webkit-backface-visibility: hidden;
  backface-visibility: hidden;
  contain: layout paint style;
}
.sheet.show {
  transform: translate3d(0, 0, 0) !important;
  transition: transform var(--am-open-dur) var(--am-open) !important;
}
.sheet.dragging {
  transition: none !important;
}

/* Header: crisp solid surface (removing live backdrop-filter kills frame drops!) */
.sheet-nav {
  background: var(--bg) !important;
  -webkit-backdrop-filter: none !important;
  backdrop-filter: none !important;
  border-bottom: 0.5px solid var(--sep) !important;
  touch-action: none;
}

/* Remove per-child stagger delays so the whole card glides as ONE piece */
.sheet .sheet-body > *,
.sheet:not(.show) .sheet-body > *,
.sheet.show .sheet-body > * {
  opacity: 1 !important;
  transform: none !important;
  transition: none !important;
  transition-delay: 0s !important;
}

/* While sheet is animating/open, disable blur on hidden background dock/exit */
body.sheet-open .dock,
body.sheet-open .fab-secondary,
body.sheet-open #ysb-native-exit {
  -webkit-backdrop-filter: none !important;
  backdrop-filter: none !important;
  transition: opacity 0.2s ease, transform 0.32s var(--am-close) !important;
}

/* iPad centered modal keeps the same fluid Apple Music curve */
@media (min-width: 768px) {
  html.device-ipad .sheet {
    transform: translate3d(-50%, -44%, 0) scale(0.92) !important;
    opacity: 0 !important;
    border-radius: 26px !important;
    transition:
      transform 0.28s var(--am-close),
      opacity 0.22s ease !important;
  }
  html.device-ipad .sheet.show {
    transform: translate3d(-50%, -50%, 0) scale(1) !important;
    opacity: 1 !important;
    transition:
      transform 0.48s var(--am-open),
      opacity 0.3s ease !important;
  }
}


/* ==========================================================================
   YSBills · 60/120fps WKWebView Performance Lock
   Root causes fixed:
   1. Removed full-page transform scale(0.93) during sheet open/close
      (re-compositing the entire scrolled page every frame caused lag).
   2. Removed excessive will-change layers (kept strictly on .sheet/.sheet-mask).
   3. Replaced heavy 24-48px blur passes with crisp high-alpha translucent fills
      on secondary chrome; kept lightweight 12px frost ONLY on floating Dock/FAB.
   4. Switched sheet easing to CoreAnimation-native cubic-bezier curve.
   ========================================================================== */

/* Keep background page completely stationary during modal transitions -> huge FPS boost */
.page,
body.sheet-open .page.active,
body.sheet-closing .page.active {
  transform: none !important;
  border-radius: 0 !important;
  will-change: auto !important;
  transition: none !important;
}

/* Remove excessive GPU layer promotion on static/inner elements */
.hero, .month-strip, .mini-stats, .section, .dock-wrap, .dock-thumb,
.fab, .fab-secondary, .seg-thumb, .toast, .alert-box,
.sheet .sheet-body > * {
  will-change: auto !important;
}

/* Keep CoreAnimation-native GPU layers strictly on the moving sheet & scrim */
.sheet-mask {
  background: rgba(0, 0, 0, 0.36) !important;
  will-change: opacity !important;
  transition: opacity 0.24s ease-out !important;
}
.sheet-mask.show {
  transition: opacity 0.32s ease-out !important;
}

.sheet {
  will-change: transform !important;
  transform: translate3d(0, 100%, 0) !important;
  transition: transform 0.26s cubic-bezier(0.32, 0.72, 0, 1) !important;
  box-shadow: 0 -6px 24px rgba(0, 0, 0, 0.14) !important;
  -webkit-backdrop-filter: none !important;
  backdrop-filter: none !important;
}
.sheet.show {
  transform: translate3d(0, 0, 0) !important;
  transition: transform 0.36s cubic-bezier(0.22, 1, 0.36, 1) !important;
}
.sheet.dragging {
  transition: none !important;
}

/* Lightweight frosted glass (12px max) ONLY on primary floating Dock & OCR button;
   zero blur on scrolled nav, sheet-nav, toast, alert, exit button. */
.nav.scrolled {
  background: rgba(var(--lg-bg-rgb), 0.94) !important;
  -webkit-backdrop-filter: none !important;
  backdrop-filter: none !important;
}
.sheet-nav, .toast, .alert-box, #ysb-native-exit {
  -webkit-backdrop-filter: none !important;
  backdrop-filter: none !important;
}
.toast {
  background: rgba(24, 26, 34, 0.92) !important;
}
.alert-box {
  background: rgba(var(--lg-bg-rgb), 0.96) !important;
}
#ysb-native-exit {
  background: rgba(var(--lg-bg-rgb), 0.92) !important;
}

html.device-phone .dock,
html.device-phone .fab-secondary,
.dock,
.fab-secondary {
  -webkit-backdrop-filter: blur(12px) !important;
  backdrop-filter: blur(12px) !important;
  background: rgba(var(--lg-bg-rgb), var(--lg-alpha-strong)) !important;
}
/* Drop blur completely on hidden Dock while a sheet is open */
body.sheet-open .dock,
body.sheet-open .fab-secondary {
  -webkit-backdrop-filter: none !important;
  backdrop-filter: none !important;
}
body.sheet-open .dock-wrap {
  transition: opacity 0.16s ease, transform 0.22s ease-out !important;
}

/* Fast, zero-jank card appearance on initial load */
.hero, .month-strip, .mini-stats, .section {
  animation-duration: 0.28s !important;
  animation-delay: 0s !important;
}

/* Disable box-shadow transitions on buttons/chips */
.chip, .period-chip, .opt-chip, .type-option, .btn-block,
.month-card, .mini-stat, .cell, .set-row, .dock-item, .fab, .fab-secondary {
  transition: transform 0.16s ease-out, opacity 0.14s ease-out, background-color 0.14s ease-out !important;
}


/* ==========================================================================
   YSBills · iOS 27 Floating Card (Expands Directly From '+' / OCR Button)
   Pure GPU transform(scale) + opacity with dynamic transform-origin.
   Zero blur/border-radius/width animation during motion for locked 60/120fps.
   ========================================================================== */
#sheet, #ocr-sheet {
  left: 10px !important;
  right: 10px !important;
  bottom: max(18px, calc(env(safe-area-inset-bottom, 0px) + 6px)) !important;
  max-height: calc(100vh - env(safe-area-inset-top, 0px) - max(18px, env(safe-area-inset-bottom, 0px)) - 28px) !important;
  border-radius: 34px !important;
  border: 0.5px solid var(--lg-edge) !important;
  background: var(--bg) !important;
  box-shadow:
    0 20px 56px rgba(15, 23, 42, 0.22),
    0 2px 10px rgba(15, 23, 42, 0.08),
    inset 0 1px 0 rgba(255, 255, 255, 0.55) !important;
  -webkit-backdrop-filter: none !important;
  backdrop-filter: none !important;

  /* Closed: tucked tightly inside the '+' button */
  transform-origin: calc(100% - 41px) calc(100% - 35px);
  transform: translate3d(0, 0, 0) scale(0.10) !important;
  opacity: 0 !important;
  pointer-events: none !important;
  transition:
    transform 0.24s cubic-bezier(0.40, 0.00, 0.72, 1.00),
    opacity 0.16s ease-in !important;
  will-change: transform, opacity !important;
}

#sheet.show, #ocr-sheet.show {
  transform: translate3d(0, 0, 0) scale(1) !important;
  opacity: 1 !important;
  pointer-events: auto !important;
  transition:
    transform 0.36s cubic-bezier(0.20, 1.00, 0.32, 1.00),
    opacity 0.18s ease-out !important;
}

/* Remove bottom-sheet drag grabber since card emerges from the '+' button */
#sheet .sheet-nav::before,
#ocr-sheet .sheet-nav::before {
  display: none !important;
}
#sheet .sheet-nav,
#ocr-sheet .sheet-nav {
  padding-top: 8px !important;
  height: 58px !important;
  border-radius: 34px 34px 0 0 !important;
  background: var(--bg) !important;
  border-bottom: 0.5px solid var(--sep) !important;
}

/* Gentle scrim so card pops cleanly without slowing GPU */
#mask, #ocr-mask {
  background: rgba(0, 0, 0, 0.30) !important;
  transition: opacity 0.22s ease-out !important;
}
#mask.show, #ocr-mask.show {
  transition: opacity 0.28s ease-out !important;
}

/* iPad: keep centered floating card but still expand smoothly */
@media (min-width: 768px) {
  html.device-ipad #sheet,
  html.device-ipad #ocr-sheet {
    left: 50% !important;
    right: auto !important;
    bottom: auto !important;
    top: 50% !important;
    width: min(520px, 90vw) !important;
    border-radius: 30px !important;
    transform: translate3d(-50%, -50%, 0) scale(0.86) !important;
    opacity: 0 !important;
  }
  html.device-ipad #sheet.show,
  html.device-ipad #ocr-sheet.show {
    transform: translate3d(-50%, -50%, 0) scale(1) !important;
    opacity: 1 !important;
  }
}


/* ==========================================================================
   YSBills · Full-Screen '记一笔' & '识图记账' + iOS 27 Liquid Glass Sheen
   - True edge-to-edge full screen with proper safe-area insets.
   - Single-row scrollable currency strip frees ~175px so ALL content fits
     cleanly on one screen with zero clipping or crowding.
   - Pure GPU expand-from-'+' animation + lightweight specular sheen sweep
     (zero heavy backdrop-filter during motion -> locked 60/120fps).
   ========================================================================== */
#sheet, #ocr-sheet {
  top: 0 !important;
  left: 0 !important;
  right: 0 !important;
  bottom: 0 !important;
  width: 100% !important;
  height: 100% !important;
  max-height: 100% !important;
  border-radius: 0 !important;
  border: 0 !important;
  box-shadow: none !important;
  background: var(--bg) !important;
  -webkit-backdrop-filter: none !important;
  backdrop-filter: none !important;
  overflow: hidden !important;

  /* Expand smoothly from '+' / OCR button center */
  transform-origin: calc(100% - 48px) calc(100% - 56px);
  transform: translate3d(0, 0, 0) scale(0.08) !important;
  opacity: 0 !important;
  pointer-events: none !important;
  transition:
    transform 0.24s cubic-bezier(0.40, 0.00, 0.72, 1.00),
    opacity 0.16s ease-in !important;
  will-change: transform, opacity !important;
}

#sheet.show, #ocr-sheet.show {
  transform: translate3d(0, 0, 0) scale(1) !important;
  opacity: 1 !important;
  pointer-events: auto !important;
  transition:
    transform 0.38s cubic-bezier(0.18, 1.00, 0.30, 1.00),
    opacity 0.18s ease-out !important;
}

/* iOS 27 Liquid Glass specular light-sweep on open (pure GPU transform/opacity) */
@keyframes lgSheenSweep {
  0%   { opacity: 0.55; transform: translate3d(25%, 35%, 0) scale(0.85); }
  55%  { opacity: 0.32; transform: translate3d(-5%, -5%, 0) scale(1.05); }
  100% { opacity: 0;    transform: translate3d(-25%, -30%, 0) scale(1.15); }
}
#sheet::after, #ocr-sheet::after {
  content: "";
  position: absolute;
  inset: -15%;
  pointer-events: none;
  z-index: 20;
  opacity: 0;
  background: radial-gradient(
    ellipse 70% 55% at 65% 65%,
    rgba(255, 255, 255, 0.55) 0%,
    rgba(130, 190, 255, 0.22) 32%,
    transparent 68%
  );
}
#sheet.show::after, #ocr-sheet.show::after {
  animation: lgSheenSweep 0.48s cubic-bezier(0.22, 1, 0.36, 1) forwards;
}
html.theme-dark #sheet::after,
html.theme-dark #ocr-sheet::after {
  background: radial-gradient(
    ellipse 70% 55% at 65% 65%,
    rgba(255, 255, 255, 0.22) 0%,
    rgba(100, 180, 255, 0.14) 35%,
    transparent 68%
  );
}

/* Full-screen header with exact top safe area & iOS 27 glass capsule buttons */
#sheet .sheet-nav,
#ocr-sheet .sheet-nav {
  padding: calc(env(safe-area-inset-top, 0px) + 8px) 16px 10px !important;
  height: auto !important;
  min-height: calc(52px + env(safe-area-inset-top, 0px)) !important;
  border-radius: 0 !important;
  background: var(--bg) !important;
  border-bottom: 0.5px solid var(--sep) !important;
  box-sizing: border-box !important;
}
#sheet .sheet-nav .nav-btn.cancel,
#ocr-sheet .sheet-nav .nav-btn.cancel {
  background: rgba(var(--lg-bg-rgb), 0.78) !important;
  border: 0.5px solid var(--lg-edge) !important;
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, var(--lg-spec)), 0 2px 8px rgba(15, 23, 42, 0.05) !important;
}
#sheet .sheet-nav .nav-btn.done,
#ocr-sheet .sheet-nav .nav-btn.done {
  border: 0.5px solid rgba(255, 255, 255, 0.30) !important;
  box-shadow: 0 3px 12px var(--accent-glow), inset 0 1px 0 rgba(255, 255, 255, 0.38) !important;
}

/* Full-screen body spacing so ALL fields & save button fit cleanly without clipping */
#sheet .sheet-body,
#ocr-sheet .sheet-body {
  padding: 16px 16px calc(24px + env(safe-area-inset-bottom, 0px)) !important;
  display: flex;
  flex-direction: column;
}
#sheet .type-picker {
  margin-bottom: 14px !important;
}
#sheet .type-option {
  height: 46px !important;
}
#sheet .form-section {
  margin-bottom: 14px !important;
}

/* Compact horizontal single-row scrollable currency pills (frees ~175px vertically!) */
#tx-currency-chips {
  display: flex !important;
  flex-wrap: nowrap !important;
  justify-content: flex-start !important;
  overflow-x: auto !important;
  -webkit-overflow-scrolling: touch !important;
  scrollbar-width: none !important;
  gap: 7px !important;
  padding: 6px 0 4px !important;
  margin-left: 8px !important;
  max-width: calc(100% - 80px) !important;
}
#tx-currency-chips::-webkit-scrollbar {
  display: none !important;
}
#tx-currency-chips .opt-chip {
  flex: 0 0 auto !important;
  height: 32px !important;
  padding: 0 12px !important;
  font-size: 13.5px !important;
  white-space: nowrap !important;
}

/* Keep quick category tags compact & tidy */
#sheet .suggest {
  gap: 7px !important;
  margin-bottom: 16px !important;
}
#sheet .suggest span {
  height: 32px !important;
  padding: 0 12px !important;
  font-size: 14px !important;
}
#sheet .btn-block {
  height: 50px !important;
  margin-top: auto !important;
  flex-shrink: 0 !important;
}

/* iPad keeps clean centered modal look */
@media (min-width: 768px) {
  html.device-ipad #sheet,
  html.device-ipad #ocr-sheet {
    top: 50% !important;
    left: 50% !important;
    right: auto !important;
    bottom: auto !important;
    width: min(520px, 90vw) !important;
    height: auto !important;
    max-height: 88vh !important;
    border-radius: 30px !important;
    border: 0.5px solid var(--lg-edge) !important;
    box-shadow: 0 24px 64px rgba(0, 0, 0, 0.22) !important;
    transform-origin: center center !important;
    transform: translate3d(-50%, -50%, 0) scale(0.88) !important;
  }
  html.device-ipad #sheet.show,
  html.device-ipad #ocr-sheet.show {
    transform: translate3d(-50%, -50%, 0) scale(1) !important;
  }
  html.device-ipad #sheet .sheet-nav,
  html.device-ipad #ocr-sheet .sheet-nav {
    padding: 12px 16px !important;
    min-height: 56px !important;
  }
}


/* Match '全部 / 收入 / 支出' segmented bar animation exactly to the Dock */
#segmented .seg-thumb {
  left: 3px;
  top: 3px;
  bottom: 3px;
  transition:
    transform 0.46s var(--ios-spring),
    width 0.36s var(--ios-spring) !important;
  -webkit-transform: translate3d(0, 0, 0) scaleX(1);
  transform: translate3d(0, 0, 0) scaleX(1);
  transform-origin: center center;
}
#segmented button {
  transition:
    color 0.28s var(--ios-spring-soft),
    transform 0.26s var(--ios-spring-pop) !important;
}
#segmented button:active {
  transform: scale(0.92) translateZ(0) !important;
  transition: transform 0.09s ease-out !important;
}
#segmented button.active {
  font-weight: 650;
}


/* ==========================================================================
   YSBills · Refined Dark Mode Color Luminance (OLED-friendly, low glare)
   Applies equally to manual dark theme (.theme-dark) and system dark mode.
   ========================================================================== */
html.theme-dark, html.theme-dark:root {
  --green: #4ab56a;
  --red: #d45b54;
  --orange: #d49440;
}
html.theme-dark .hero {
  background:
    radial-gradient(110% 80% at 88% -15%, rgba(255, 255, 255, 0.08) 0%, transparent 55%),
    linear-gradient(155deg,
      color-mix(in srgb, var(--accent) 56%, #0c1220) 0%,
      color-mix(in srgb, var(--accent) 44%, #090d18) 56%,
      color-mix(in srgb, var(--accent) 32%, #060912) 100%) !important;
  border: 0.5px solid color-mix(in srgb, var(--accent) 28%, rgba(255, 255, 255, 0.12)) !important;
  box-shadow:
    0 10px 26px rgba(0, 0, 0, 0.48),
    inset 0 1px 0 rgba(255, 255, 255, 0.12),
    inset 0 -1px 0 rgba(0, 0, 0, 0.25) !important;
}
html.theme-dark .hero::before {
  background: linear-gradient(165deg, rgba(255, 255, 255, 0.09) 0%, transparent 36%) !important;
  opacity: 0.6 !important;
}
html.theme-dark .hero-balance {
  color: rgba(255, 255, 255, 0.92) !important;
  text-shadow: none !important;
}
html.theme-dark .hero-label,
html.theme-dark .hero-col-label {
  color: rgba(226, 232, 240, 0.68) !important;
}
html.theme-dark .hero-col-value {
  color: rgba(255, 255, 255, 0.88) !important;
}
html.theme-dark .hero-row,
html.theme-dark .hero-col + .hero-col {
  border-color: rgba(255, 255, 255, 0.12) !important;
}
html.theme-dark .fab {
  background:
    radial-gradient(90% 90% at 30% 15%, rgba(255, 255, 255, 0.16) 0%, transparent 55%),
    linear-gradient(160deg,
      color-mix(in srgb, var(--accent) 68%, #101829) 0%,
      color-mix(in srgb, var(--accent) 56%, #0b1120) 55%,
      color-mix(in srgb, var(--accent) 46%, #080c16) 100%) !important;
  border: 0.5px solid color-mix(in srgb, var(--accent) 34%, rgba(255, 255, 255, 0.16)) !important;
  color: rgba(255, 255, 255, 0.92) !important;
  box-shadow:
    0 8px 20px rgba(0, 0, 0, 0.46),
    inset 0 1px 0 rgba(255, 255, 255, 0.20),
    inset 0 -1px 0 rgba(0, 0, 0, 0.26) !important;
}
html.theme-dark .fab-secondary,
html.theme-dark .dock-item.active {
  color: color-mix(in srgb, var(--accent) 78%, #d4e4ff) !important;
}
html.theme-dark .period-chip.active {
  background: rgba(255, 255, 255, 0.20) !important;
  color: rgba(255, 255, 255, 0.92) !important;
  border: 0.5px solid rgba(255, 255, 255, 0.14) !important;
}
html.theme-dark .chip.active,
html.theme-dark .opt-chip.active,
html.theme-dark .btn-block,
html.theme-dark #sheet .sheet-nav .nav-btn.done,
html.theme-dark #ocr-sheet .sheet-nav .nav-btn.done {
  background: color-mix(in srgb, var(--accent) 62%, #0c1220) !important;
  color: rgba(255, 255, 255, 0.92) !important;
  border: 0.5px solid color-mix(in srgb, var(--accent) 34%, rgba(255, 255, 255, 0.14)) !important;
  box-shadow: 0 2px 10px rgba(0, 0, 0, 0.30), inset 0 1px 0 rgba(255, 255, 255, 0.14) !important;
}
html.theme-dark .cell-icon.income {
  background: linear-gradient(135deg, #2f7d47, #27683b) !important;
}
html.theme-dark .cell-icon.expend {
  background: linear-gradient(135deg, #9c3d37, #81302b) !important;
}
html.theme-dark .set-icon.blue,
html.theme-dark .set-icon.accent {
  background: color-mix(in srgb, var(--accent) 64%, #0b101c) !important;
}
html.theme-dark .set-icon.green  { background: #2c7a44 !important; }
html.theme-dark .set-icon.orange { background: #a16823 !important; }
html.theme-dark .set-icon.red    { background: #9c3d37 !important; }
html.theme-dark .set-icon.purple { background: #6f3b96 !important; }
html.theme-dark .set-icon.teal   { background: #266f7f !important; }

/* Mirror exact same low-glare dark mode palette for system dark mode */
@media (prefers-color-scheme: dark) {
  html.theme-system, html.theme-system:root {
    --green: #4ab56a;
    --red: #d45b54;
    --orange: #d49440;
  }
  html.theme-system .hero {
    background:
      radial-gradient(110% 80% at 88% -15%, rgba(255, 255, 255, 0.08) 0%, transparent 55%),
      linear-gradient(155deg,
        color-mix(in srgb, var(--accent) 56%, #0c1220) 0%,
        color-mix(in srgb, var(--accent) 44%, #090d18) 56%,
        color-mix(in srgb, var(--accent) 32%, #060912) 100%) !important;
    border: 0.5px solid color-mix(in srgb, var(--accent) 28%, rgba(255, 255, 255, 0.12)) !important;
    box-shadow:
      0 10px 26px rgba(0, 0, 0, 0.48),
      inset 0 1px 0 rgba(255, 255, 255, 0.12),
      inset 0 -1px 0 rgba(0, 0, 0, 0.25) !important;
  }
  html.theme-system .hero::before {
    background: linear-gradient(165deg, rgba(255, 255, 255, 0.09) 0%, transparent 36%) !important;
    opacity: 0.6 !important;
  }
  html.theme-system .hero-balance {
    color: rgba(255, 255, 255, 0.92) !important;
    text-shadow: none !important;
  }
  html.theme-system .hero-label,
  html.theme-system .hero-col-label {
    color: rgba(226, 232, 240, 0.68) !important;
  }
  html.theme-system .hero-col-value {
    color: rgba(255, 255, 255, 0.88) !important;
  }
  html.theme-system .hero-row,
  html.theme-system .hero-col + .hero-col {
    border-color: rgba(255, 255, 255, 0.12) !important;
  }
  html.theme-system .fab {
    background:
      radial-gradient(90% 90% at 30% 15%, rgba(255, 255, 255, 0.16) 0%, transparent 55%),
      linear-gradient(160deg,
        color-mix(in srgb, var(--accent) 68%, #101829) 0%,
        color-mix(in srgb, var(--accent) 56%, #0b1120) 55%,
        color-mix(in srgb, var(--accent) 46%, #080c16) 100%) !important;
    border: 0.5px solid color-mix(in srgb, var(--accent) 34%, rgba(255, 255, 255, 0.16)) !important;
    color: rgba(255, 255, 255, 0.92) !important;
    box-shadow:
      0 8px 20px rgba(0, 0, 0, 0.46),
      inset 0 1px 0 rgba(255, 255, 255, 0.20),
      inset 0 -1px 0 rgba(0, 0, 0, 0.26) !important;
  }
  html.theme-system .fab-secondary,
  html.theme-system .dock-item.active {
    color: color-mix(in srgb, var(--accent) 78%, #d4e4ff) !important;
  }
  html.theme-system .period-chip.active {
    background: rgba(255, 255, 255, 0.20) !important;
    color: rgba(255, 255, 255, 0.92) !important;
    border: 0.5px solid rgba(255, 255, 255, 0.14) !important;
  }
  html.theme-system .chip.active,
  html.theme-system .opt-chip.active,
  html.theme-system .btn-block,
  html.theme-system #sheet .sheet-nav .nav-btn.done,
  html.theme-system #ocr-sheet .sheet-nav .nav-btn.done {
    background: color-mix(in srgb, var(--accent) 62%, #0c1220) !important;
    color: rgba(255, 255, 255, 0.92) !important;
    border: 0.5px solid color-mix(in srgb, var(--accent) 34%, rgba(255, 255, 255, 0.14)) !important;
    box-shadow: 0 2px 10px rgba(0, 0, 0, 0.30), inset 0 1px 0 rgba(255, 255, 255, 0.14) !important;
  }
  html.theme-system .cell-icon.income {
    background: linear-gradient(135deg, #2f7d47, #27683b) !important;
  }
  html.theme-system .cell-icon.expend {
    background: linear-gradient(135deg, #9c3d37, #81302b) !important;
  }
  html.theme-system .set-icon.blue,
  html.theme-system .set-icon.accent {
    background: color-mix(in srgb, var(--accent) 64%, #0b101c) !important;
  }
  html.theme-system .set-icon.green  { background: #2c7a44 !important; }
  html.theme-system .set-icon.orange { background: #a16823 !important; }
  html.theme-system .set-icon.red    { background: #9c3d37 !important; }
  html.theme-system .set-icon.purple { background: #6f3b96 !important; }
  html.theme-system .set-icon.teal   { background: #266f7f !important; }
}


/* iOS 27 Interactive Swipe-Back Gesture feedback (GPU-only) */
.set-subpage.swipe-dragging,
#page-settings.swipe-dragging {
  transition: none !important;
  animation: none !important;
  will-change: transform;
  box-shadow: -8px 0 24px rgba(0, 0, 0, 0.14);
}
.set-subpage.swipe-settle,
#page-settings.swipe-settle {
  transition: transform 0.28s cubic-bezier(0.22, 1, 0.36, 1) !important;
}
#swipe-back-pill {
  position: fixed;
  top: 50%;
  left: 8px;
  z-index: 950;
  width: 34px;
  height: 34px;
  border-radius: 50%;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(var(--lg-bg-rgb), 0.90);
  border: 0.5px solid var(--lg-edge);
  box-shadow: 0 4px 14px rgba(0, 0, 0, 0.16);
  color: var(--label);
  opacity: 0;
  pointer-events: none;
  transform: translate3d(-16px, -50%, 0) scale(0.8);
  transition: opacity 0.16s ease, transform 0.16s ease;
}
#swipe-back-pill svg {
  width: 16px;
  height: 16px;
  stroke: currentColor;
  stroke-width: 2.2;
  stroke-linecap: round;
  stroke-linejoin: round;
  fill: none;
}
#swipe-back-pill.visible {
  opacity: 1;
}


/* ==========================================================================
   YSBills · Swipe-Back Specificity Override (fixes !important lock)
   & Active Category Pill Highlight
   ========================================================================== */
#sheet.swipe-dragging,
#ocr-sheet.swipe-dragging,
#page-settings.swipe-dragging,
.set-subpage.swipe-dragging {
  transition: none !important;
  animation: none !important;
  transform: var(--swipe-tx, translate3d(0, 0, 0)) !important;
  box-shadow: -10px 0 28px rgba(0, 0, 0, 0.16) !important;
}
#sheet.swipe-settle,
#ocr-sheet.swipe-settle,
#page-settings.swipe-settle,
.set-subpage.swipe-settle {
  transition: transform 0.24s cubic-bezier(0.22, 1, 0.36, 1) !important;
  transform: var(--swipe-tx, translate3d(0, 0, 0)) !important;
}
#sheet .sheet-body,
#ocr-sheet .sheet-body,
#settings-scroll,
#page-settings {
  touch-action: pan-y;
}

/* Active category pill in '记一笔' matches accent color */
#sheet .suggest span {
  transition: background-color 0.18s ease, color 0.18s ease, transform 0.14s ease !important;
}
#sheet .suggest span.active {
  background: var(--accent) !important;
  color: #ffffff !important;
  font-weight: 600 !important;
  box-shadow: 0 2px 8px var(--accent-glow) !important;
}
html.theme-dark #sheet .suggest span.active {
  background: color-mix(in srgb, var(--accent) 62%, #0c1220) !important;
  color: rgba(255, 255, 255, 0.92) !important;
  border: 0.5px solid color-mix(in srgb, var(--accent) 34%, rgba(255, 255, 255, 0.14)) !important;
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.28) !important;
}
@media (prefers-color-scheme: dark) {
  html.theme-system #sheet .suggest span.active {
    background: color-mix(in srgb, var(--accent) 62%, #0c1220) !important;
    color: rgba(255, 255, 255, 0.92) !important;
    border: 0.5px solid color-mix(in srgb, var(--accent) 34%, rgba(255, 255, 255, 0.14)) !important;
    box-shadow: 0 2px 8px rgba(0, 0, 0, 0.28) !important;
  }
}


/* ==========================================================================
   YSBills · Unified iOS 27 Capsule Button System
   Every primary, secondary, chip, pill, and icon button shares one geometry,
   border-hairline, specular highlight, and tactile press curve.
   ========================================================================== */
:root {
  --btn-h-lg: 50px;
  --btn-h-md: 36px;
  --btn-h-sm: 32px;
  --btn-border-light: rgba(15, 23, 42, 0.10);
  --btn-border-dark: rgba(255, 255, 255, 0.13);
  --btn-border: var(--btn-border-light);
}
html.theme-dark, html.theme-dark:root {
  --btn-border: var(--btn-border-dark);
}
@media (prefers-color-scheme: dark) {
  html.theme-system, html.theme-system:root {
    --btn-border: var(--btn-border-dark);
  }
}

/* Base pill geometry & consistent tactile press for all buttons */
.btn-block,
.nav-btn,
.sheet-nav .nav-btn.cancel,
.sheet-nav .nav-btn.done,
.chip,
.period-chip,
.opt-chip,
#sheet .suggest span,
.type-option,
#ysb-native-exit,
.cell-delete {
  border-radius: 999px !important;
  font-weight: 580 !important;
  letter-spacing: -0.15px;
  -webkit-tap-highlight-color: transparent;
  transition:
    transform 0.16s cubic-bezier(0.22, 1, 0.36, 1),
    background-color 0.16s ease,
    color 0.16s ease,
    opacity 0.14s ease !important;
}
.btn-block:active,
.nav-btn:active,
.chip:active,
.period-chip:active,
.opt-chip:active,
#sheet .suggest span:active,
.type-option:active,
#ysb-native-exit:active,
.cell-delete:active {
  transform: scale(0.94) !important;
}

/* Neutral / Secondary pill buttons (unified surface + subtle hairline) */
.chip,
.period-chip,
.opt-chip,
#sheet .suggest span,
.sheet-nav .nav-btn.cancel,
#sheet .sheet-nav .nav-btn.cancel,
#ocr-sheet .sheet-nav .nav-btn.cancel,
.cell-delete {
  background: var(--fill) !important;
  color: var(--label) !important;
  border: 0.5px solid var(--btn-border) !important;
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.35) !important;
}
html.theme-dark .chip,
html.theme-dark .period-chip,
html.theme-dark .opt-chip,
html.theme-dark #sheet .suggest span,
html.theme-dark .sheet-nav .nav-btn.cancel,
html.theme-dark .cell-delete {
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.08) !important;
}
.cell-delete {
  color: var(--red) !important;
}

/* Primary / Active pill buttons (unified accent fill + soft rim) */
.btn-block,
.sheet-nav .nav-btn.done,
#sheet .sheet-nav .nav-btn.done,
#ocr-sheet .sheet-nav .nav-btn.done,
.chip.active,
.opt-chip.active,
#sheet .suggest span.active {
  background: var(--accent) !important;
  color: #ffffff !important;
  border: 0.5px solid rgba(255, 255, 255, 0.24) !important;
  font-weight: 640 !important;
  box-shadow: 0 3px 10px color-mix(in srgb, var(--accent) 26%, transparent), inset 0 1px 0 rgba(255, 255, 255, 0.28) !important;
}
html.theme-dark .btn-block,
html.theme-dark .sheet-nav .nav-btn.done,
html.theme-dark .chip.active,
html.theme-dark .opt-chip.active,
html.theme-dark #sheet .suggest span.active {
  background: color-mix(in srgb, var(--accent) 62%, #0c1220) !important;
  color: rgba(255, 255, 255, 0.92) !important;
  border: 0.5px solid color-mix(in srgb, var(--accent) 34%, rgba(255, 255, 255, 0.14)) !important;
  box-shadow: 0 2px 10px rgba(0, 0, 0, 0.30), inset 0 1px 0 rgba(255, 255, 255, 0.14) !important;
}
@media (prefers-color-scheme: dark) {
  html.theme-system .btn-block,
  html.theme-system .sheet-nav .nav-btn.done,
  html.theme-system .chip.active,
  html.theme-system .opt-chip.active,
  html.theme-system #sheet .suggest span.active {
    background: color-mix(in srgb, var(--accent) 62%, #0c1220) !important;
    color: rgba(255, 255, 255, 0.92) !important;
    border: 0.5px solid color-mix(in srgb, var(--accent) 34%, rgba(255, 255, 255, 0.14)) !important;
    box-shadow: 0 2px 10px rgba(0, 0, 0, 0.30), inset 0 1px 0 rgba(255, 255, 255, 0.14) !important;
  }
}

/* Period chips active: unified muted monochrome pill */
.period-chip.active {
  background: var(--label) !important;
  color: var(--bg) !important;
  border-color: transparent !important;
  font-weight: 640 !important;
}
html.theme-dark .period-chip.active {
  background: rgba(255, 255, 255, 0.22) !important;
  color: rgba(255, 255, 255, 0.94) !important;
  border: 0.5px solid rgba(255, 255, 255, 0.14) !important;
}
@media (prefers-color-scheme: dark) {
  html.theme-system .period-chip.active {
    background: rgba(255, 255, 255, 0.22) !important;
    color: rgba(255, 255, 255, 0.94) !important;
    border: 0.5px solid rgba(255, 255, 255, 0.14) !important;
  }
}

/* Unified chip heights across the whole app */
.chip, .period-chip, .opt-chip, #sheet .suggest span {
  height: var(--btn-h-sm) !important;
  padding: 0 13px !important;
  font-size: 13.5px !important;
}
.type-option {
  height: 46px !important;
  border: 0.5px solid var(--btn-border) !important;
  background: var(--card) !important;
  font-weight: 620 !important;
}
.type-option.income.active {
  background: color-mix(in srgb, var(--green) 16%, var(--card)) !important;
  color: var(--green) !important;
  border-color: color-mix(in srgb, var(--green) 42%, transparent) !important;
  box-shadow: none !important;
}
.type-option.expend.active {
  background: color-mix(in srgb, var(--red) 16%, var(--card)) !important;
  color: var(--red) !important;
  border-color: color-mix(in srgb, var(--red) 42%, transparent) !important;
  box-shadow: none !important;
}
.btn-block {
  height: var(--btn-h-lg) !important;
  font-size: 16.5px !important;
}

/* Keep sheet cancel/done balanced pill size */
#sheet .sheet-nav .nav-btn.cancel,
#sheet .sheet-nav .nav-btn.done,
#ocr-sheet .sheet-nav .nav-btn.cancel,
#ocr-sheet .sheet-nav .nav-btn.done {
  height: var(--btn-h-md) !important;
  min-width: 72px !important;
  padding: 0 16px !important;
  font-size: 15.5px !important;
}

/* Ensure BariStore-style swipe never collides with text selection or horizontal scroll */
#sheet, #ocr-sheet, #page-settings, .set-subpage {
  -webkit-user-select: none;
  user-select: none;
  touch-action: pan-y;
}
#sheet input, #sheet textarea, #ocr-sheet input, #ocr-sheet textarea, #page-settings input {
  -webkit-user-select: text;
  user-select: text;
}


/* Fix clipped drop-shadow halo inside overflow-x scrollable pill strips */
#tx-currency-chips {
  padding: 6px 2px 6px !important;
}
#tx-currency-chips .opt-chip,
#tx-currency-chips .opt-chip.active,
.chips .chip,
.chips .chip.active,
.period-bar .period-chip,
.period-bar .period-chip.active {
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.28) !important;
}
html.theme-dark #tx-currency-chips .opt-chip,
html.theme-dark #tx-currency-chips .opt-chip.active,
html.theme-dark .chips .chip,
html.theme-dark .chips .chip.active,
html.theme-dark .period-bar .period-chip,
html.theme-dark .period-bar .period-chip.active {
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.12) !important;
}


/* ==========================================================================
   YSBills · Apple HIG Minimalist Polish
   Elegant proportions, centered currency row, quiet hairline separators,
   and crisp alignment across Home, Settings, and '记一笔'.
   ========================================================================== */
#sheet .form-section {
  border-radius: 20px !important;
  overflow: hidden;
  border: 0.5px solid var(--sep) !important;
  background: var(--card) !important;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.02) !important;
}
#sheet .form-row {
  min-height: 50px !important;
  padding: 0 16px !important;
  align-items: center !important;
}
#sheet .form-row + .form-row::before {
  left: 16px !important;
  right: 0 !important;
  background: var(--sep) !important;
  height: 0.5px !important;
}
#sheet .form-label {
  width: 64px !important;
  font-size: 15.5px !important;
  font-weight: 500 !important;
  color: var(--label) !important;
  letter-spacing: -0.2px;
}
#sheet .form-field {
  font-size: 16px !important;
  font-weight: 450 !important;
  letter-spacing: -0.2px;
}

/* Redesigned Apple-style Currency Selector Row */
#sheet .form-row.currency-row {
  display: flex !important;
  flex-direction: column !important;
  align-items: stretch !important;
  min-height: auto !important;
  padding: 12px 0 10px !important;
}
.currency-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 16px 8px;
}
.currency-current {
  font-size: 14px;
  font-weight: 500;
  color: var(--label2);
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.15px;
}
.currency-strip-wrap {
  width: 100%;
  overflow: hidden;
}
#tx-currency-chips {
  display: flex !important;
  flex-wrap: nowrap !important;
  align-items: center !important;
  justify-content: flex-start !important;
  gap: 8px !important;
  width: 100% !important;
  max-width: 100% !important;
  margin: 0 !important;
  padding: 2px 16px 4px !important;
  overflow-x: auto !important;
  -webkit-overflow-scrolling: touch !important;
  scrollbar-width: none !important;
  box-sizing: border-box !important;
}
#tx-currency-chips .opt-chip {
  flex: 0 0 auto !important;
  display: inline-flex !important;
  align-items: center !important;
  justify-content: center !important;
  height: 32px !important;
  line-height: 1 !important;
  padding: 0 13px !important;
  font-size: 13px !important;
  font-weight: 550 !important;
  letter-spacing: -0.1px !important;
  font-variant-numeric: tabular-nums !important;
  border-radius: 999px !important;
  background: var(--fill) !important;
  color: var(--label) !important;
  border: 0.5px solid transparent !important;
  box-shadow: none !important;
  white-space: nowrap !important;
}
#tx-currency-chips .opt-chip.active {
  background: var(--accent) !important;
  color: #ffffff !important;
  font-weight: 600 !important;
  border-color: transparent !important;
  box-shadow: none !important;
}
html.theme-dark #tx-currency-chips .opt-chip.active {
  background: color-mix(in srgb, var(--accent) 62%, #0c1220) !important;
  color: rgba(255, 255, 255, 0.94) !important;
}
@media (prefers-color-scheme: dark) {
  html.theme-system #tx-currency-chips .opt-chip.active {
    background: color-mix(in srgb, var(--accent) 62%, #0c1220) !important;
    color: rgba(255, 255, 255, 0.94) !important;
  }
}
.fx-preview {
  font-size: 12.5px;
  color: var(--label2);
  text-align: right;
  padding: 4px 16px 0;
  font-variant-numeric: tabular-nums;
}
.fx-preview:empty {
  display: none !important;
}

/* Cleaner quick category pills — calm Apple spacing, zero harsh shadow */
#sheet .suggest {
  gap: 8px !important;
  margin-top: 2px !important;
  margin-bottom: 18px !important;
  justify-content: flex-start !important;
}
#sheet .suggest span {
  height: 34px !important;
  padding: 0 13px !important;
  font-size: 13.5px !important;
  font-weight: 500 !important;
  border-radius: 999px !important;
  border: 0.5px solid transparent !important;
  box-shadow: none !important;
}
#sheet .suggest span.active {
  box-shadow: none !important;
  font-weight: 600 !important;
}

/* Clean, refined primary & secondary sheet chrome */
#sheet .type-picker {
  gap: 10px !important;
  margin-bottom: 16px !important;
}
#sheet .type-option {
  height: 46px !important;
  font-size: 15.5px !important;
  font-weight: 580 !important;
  border-radius: 999px !important;
  box-shadow: none !important;
}
#sheet .btn-block {
  height: 50px !important;
  font-size: 16px !important;
  font-weight: 620 !important;
  border-radius: 999px !important;
  letter-spacing: -0.1px !important;
  box-shadow: none !important;
}
#sheet .sheet-nav .nav-btn.cancel,
#sheet .sheet-nav .nav-btn.done {
  box-shadow: none !important;
  font-size: 15px !important;
  font-weight: 580 !important;
}

/* Calm, refined Apple HIG typography & card spacing across Home & Settings */
.section-header, .set-section-title {
  font-size: 12.5px !important;
  font-weight: 550 !important;
  letter-spacing: 0.01em !important;
  color: var(--label2) !important;
}
.month-card, .mini-stat {
  border-radius: 18px !important;
  box-shadow: none !important;
}
.month-card-label, .mini-stat-label {
  font-size: 12px !important;
  font-weight: 500 !important;
}
.month-card-value, .mini-stat-value {
  font-weight: 640 !important;
  letter-spacing: -0.35px !important;
}
.group, .set-group {
  border-radius: 20px !important;
  box-shadow: none !important;
}


/* ==========================================================================
   YSBills · iOS App-Launch Corner-Radius Morph Animation
   Closed: 54px hardware R-angle tucked at the '+' / OCR button.
   Open:   expands while preserving device R-angle, then settles cleanly to
           0px full-screen flush edges — just like launching an iOS app.
   ========================================================================== */
#sheet, #ocr-sheet {
  border-radius: 54px !important;
  overflow: hidden !important;
  transform: translate3d(0, 0, 0) scale(0.08) !important;
  opacity: 0 !important;
  transition:
    transform 0.28s cubic-bezier(0.36, 0.04, 0.66, 1.00),
    border-radius 0.26s cubic-bezier(0.36, 0.04, 0.66, 1.00),
    opacity 0.20s ease-in !important;
}
#sheet.show, #ocr-sheet.show {
  border-radius: 0px !important;
  transform: translate3d(0, 0, 0) scale(1) !important;
  opacity: 1 !important;
  animation: iosAppLaunch 0.42s cubic-bezier(0.20, 1.00, 0.30, 1.00) both !important;
  transition:
    transform 0.40s cubic-bezier(0.20, 1.00, 0.30, 1.00),
    border-radius 0.40s cubic-bezier(0.20, 1.00, 0.30, 1.00),
    opacity 0.14s ease-out !important;
}
@keyframes iosAppLaunch {
  0% {
    transform: translate3d(0, 0, 0) scale(0.08);
    border-radius: 54px;
    opacity: 0;
  }
  18% {
    opacity: 1;
  }
  68% {
    border-radius: 48px;
  }
  100% {
    transform: translate3d(0, 0, 0) scale(1);
    border-radius: 0px;
    opacity: 1;
  }
}

/* Keep iPad modal centered with static 30px corners */
@media (min-width: 768px) {
  html.device-ipad #sheet,
  html.device-ipad #ocr-sheet {
    border-radius: 30px !important;
    animation: none !important;
    transform: translate3d(-50%, -50%, 0) scale(0.88) !important;
  }
  html.device-ipad #sheet.show,
  html.device-ipad #ocr-sheet.show {
    border-radius: 30px !important;
    animation: none !important;
    transform: translate3d(-50%, -50%, 0) scale(1) !important;
  }
}


/* ==========================================================================
   YSBills · Zero-Jank R-Angle Sheet Open & Close (Pure GPU Transform)
   Fixes stutter caused by per-frame border-radius animation + keyframe conflict:
   - NO @keyframes fighting transition on close.
   - NO per-frame border-radius rasterization: stays crisp 48px R-angle while
     scaling in/out, and cleanly locks to 0px flush ONLY once settled (.settled).
   ========================================================================== */
#sheet, #ocr-sheet {
  border-radius: 48px !important;
  overflow: hidden !important;
  animation: none !important;
  transform: translate3d(0, 0, 0) scale(0.08) !important;
  opacity: 0 !important;
  transition:
    transform 0.34s cubic-bezier(0.22, 1, 0.36, 1),
    opacity 0.22s cubic-bezier(0.22, 1, 0.36, 1) !important;
  will-change: transform, opacity !important;
}
#sheet.show, #ocr-sheet.show {
  border-radius: 48px !important;
  animation: none !important;
  transform: translate3d(0, 0, 0) scale(1) !important;
  opacity: 1 !important;
  transition:
    transform 0.34s cubic-bezier(0.22, 1, 0.36, 1),
    opacity 0.14s ease-out !important;
}
/* Once fully landed, snap instantaneously to 0px full-screen (0ms animation cost) */
#sheet.show.settled, #ocr-sheet.show.settled {
  border-radius: 0px !important;
}
/* Kill sheen pseudo-element animation overhead for locked 60/120fps */
#sheet::after, #ocr-sheet::after,
#sheet.show::after, #ocr-sheet.show::after {
  animation: none !important;
  opacity: 0 !important;
  display: none !important;
}

@media (min-width: 768px) {
  html.device-ipad #sheet,
  html.device-ipad #ocr-sheet,
  html.device-ipad #sheet.show,
  html.device-ipad #ocr-sheet.show,
  html.device-ipad #sheet.show.settled,
  html.device-ipad #ocr-sheet.show.settled {
    border-radius: 30px !important;
  }
}

/* ===== iOS 27 Search Focus Mode (Pure GPU Compositor) ===== */
.search-wrap {
  display: flex;
  align-items: center;
  gap: 0;
  margin-bottom: 12px;
  position: relative;
}
.search-field-box {
  position: relative;
  flex: 1 1 auto;
  min-width: 0;
}
.search-icon {
  position: absolute;
  left: 12px;
  top: 50%;
  transform: translateY(-50%);
  color: var(--label3);
  display: flex;
  align-items: center;
  justify-content: center;
  pointer-events: none;
  z-index: 2;
  transition: color 0.18s ease;
}
body.search-active .search-icon {
  color: var(--accent);
}
.search-input {
  width: 100%;
  padding-left: 36px !important;
  padding-right: 36px !important;
  font-size: 16px !important;
  -webkit-appearance: none;
  appearance: none;
  transition: background 0.2s ease, border-color 0.2s ease;
}
.search-input::-webkit-search-cancel-button,
.search-input::-webkit-search-decoration,
.search-input::-webkit-search-results-button,
.search-input::-webkit-search-results-decoration {
  display: none;
  -webkit-appearance: none;
}
.search-clear {
  position: absolute;
  right: 9px;
  top: 50%;
  width: 20px;
  height: 20px;
  border-radius: 50%;
  border: none;
  background: var(--label3);
  color: #fff;
  font-size: 13px;
  line-height: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  padding: 0;
  z-index: 2;
  opacity: 0;
  pointer-events: none;
  transform: translateY(-50%) scale(0.72);
  transition: opacity 0.16s ease, transform 0.2s cubic-bezier(0.22, 1, 0.36, 1);
}
.search-wrap.has-value .search-clear {
  opacity: 0.78;
  pointer-events: auto;
  transform: translateY(-50%) scale(1);
}
.search-clear:active {
  opacity: 1;
  transform: translateY(-50%) scale(0.9);
}
.search-cancel {
  flex: 0 0 auto;
  width: 0;
  opacity: 0;
  overflow: hidden;
  padding: 0;
  margin-left: 0;
  border: none;
  background: transparent;
  color: var(--accent);
  font-size: 16px;
  font-weight: 500;
  white-space: nowrap;
  cursor: pointer;
  pointer-events: none;
  transform: translate3d(8px, 0, 0);
  transition: width 0.24s cubic-bezier(0.22, 1, 0.36, 1),
              opacity 0.18s ease,
              margin-left 0.24s cubic-bezier(0.22, 1, 0.36, 1),
              transform 0.24s cubic-bezier(0.22, 1, 0.36, 1);
}
body.search-active .search-cancel {
  width: 44px;
  opacity: 1;
  margin-left: 8px;
  padding: 6px 2px;
  pointer-events: auto;
  transform: translate3d(0, 0, 0);
}
.search-cancel:active {
  opacity: 0.55;
}

/* Drop blur & animate floating Dock / FAB / Exit button on GPU only */
body.search-active .dock-wrap,
body.search-active #ysb-native-exit {
  opacity: 0 !important;
  pointer-events: none !important;
  transform: translate3d(0, 18px, 0) scale(0.95) !important;
  transition: opacity 0.18s cubic-bezier(0.22, 1, 0.36, 1),
              transform 0.22s cubic-bezier(0.22, 1, 0.36, 1) !important;
}
body.search-active .dock,
body.search-active .fab-secondary,
body.search-active #page-home .nav,
body.search-active #page-home .nav.scrolled {
  -webkit-backdrop-filter: none !important;
  backdrop-filter: none !important;
}

/* Pure compositor layer animation during search transition — zero height/margin reflow */
@media (max-width: 767px) {
  body.search-animating #page-home .nav,
  body.search-animating #page-home .home-side-stats,
  body.search-animating #page-home .home-side-list {
    will-change: transform, opacity;
  }
  /* Final settled state once the GPU animation has completed (pixel-matched swap) */
  body.search-settled #page-home .nav,
  body.search-settled #page-home .home-side-stats {
    display: none !important;
  }
  body.search-settled #page-home .scroll {
    padding-top: calc(env(safe-area-inset-top, 0px) + 10px) !important;
    padding-bottom: calc(env(safe-area-inset-bottom, 0px) + 28px) !important;
  }
  body.search-settled #page-home .home-side-list > .section {
    margin-top: 0 !important;
  }
  body.search-settled #page-home .home-side-list > .section > .section-header {
    margin-bottom: 6px !important;
    padding: 0 2px !important;
  }
  body.search-settled .search-wrap,
  body.search-settled .period-bar,
  body.search-settled .segmented,
  body.search-settled .chips {
    margin-bottom: 8px !important;
  }
}

html.theme-dark .search-clear {
  background: rgba(235, 235, 245, 0.36);
  color: #1c1c1e;
}
html.theme-dark .search-cancel {
  color: var(--accent-light, #5aa6ff);
}
@media (prefers-color-scheme: dark) {
  html.theme-system .search-clear {
    background: rgba(235, 235, 245, 0.36);
    color: #1c1c1e;
  }
  html.theme-system .search-cancel {
    color: var(--accent-light, #5aa6ff);
  }
}
</style>
</head>
<body>

<!-- ===== 主页：账目 ===== -->
<div class="page active" id="page-home">
<header class="nav" id="nav">
  <div class="nav-bar nav-bar-plain">
    <div class="nav-title" id="nav-title">YSBills</div>
  </div>
  <div class="large-title">
    <h1>YSBills</h1>
    <p class="large-sub" id="large-sub">本地账本 · 点右下角 ＋ 记一笔</p>
  </div>
</header>
<div class="scroll" id="scroll">
<div class="home-grid">
<div class="home-side-stats">
  <div class="hero" id="hero">
    <div class="hero-label">当前结余</div>
    <div class="hero-balance pos" id="s-balance">0.00</div>
    <div class="hero-row">
      <div class="hero-col">
        <div class="hero-col-label">总收入</div>
        <div class="hero-col-value green" id="s-income">0.00</div>
      </div>
      <div class="hero-col">
        <div class="hero-col-label">总支出</div>
        <div class="hero-col-value red" id="s-expend">0.00</div>
      </div>
    </div>
  </div>
  <div class="month-strip">
    <div class="month-card">
      <div class="month-card-label">本月支出</div>
      <div class="month-card-value" id="m-expend" style="color:var(--red)">0.00</div>
    </div>
    <div class="month-card">
      <div class="month-card-label">本周支出</div>
      <div class="month-card-value" id="w-expend" style="color:var(--orange)">0.00</div>
    </div>
    <div class="month-card">
      <div class="month-card-label">本月收入</div>
      <div class="month-card-value" id="m-income" style="color:var(--green)">0.00</div>
    </div>
  </div>
  <div id="budget-wrap" class="section" style="display:none;margin-bottom:12px">
    <div class="section-header"><span>本月预算</span><span class="section-count" id="budget-label"></span></div>
    <div class="group" style="padding:12px 16px">
      <div style="height:8px;border-radius: var(--r-xs);background:var(--fill);overflow:hidden">
        <div id="budget-bar" style="height:100%;width:0%;border-radius: var(--r-xs);background:var(--blue);transition:width 0.5s var(--spring),background 0.3s"></div>
      </div>
    </div>
  </div>
  <div class="mini-stats">
    <div class="mini-stat">
      <div class="mini-stat-label">今日支出</div>
      <div class="mini-stat-value" id="today-expend">0.00</div>
    </div>
    <div class="mini-stat">
      <div class="mini-stat-label">本月日均</div>
      <div class="mini-stat-value" id="daily-avg">0.00</div>
    </div>
    <div class="mini-stat">
      <div class="mini-stat-label">今日笔数</div>
      <div class="mini-stat-value" id="today-count">0</div>
    </div>
  </div>
  <div id="top-cats-wrap" class="section" style="display:none;margin-bottom:12px">
    <div class="section-header">分类占比</div>
    <div class="group" id="top-cats"></div>
  </div>
  </div><!-- /home-side-stats -->
<div class="home-side-list">
<div class="section">
    <div class="section-header">
      <span>最近记录</span>
      <span class="section-count" id="list-count"></span>
    </div>
    <div class="search-wrap" id="search-wrap">
      <div class="search-field-box">
        <span class="search-icon" aria-hidden="true"><svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="7.5"/><line x1="20.5" y1="20.5" x2="16.4" y2="16.4"/></svg></span>
        <input class="search-input" id="search" type="search" placeholder="搜索分类或备注" enterkeyhint="search" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" onfocus="enterSearch()" onblur="handleSearchBlur()" onkeydown="handleSearchKey(event)" oninput="onSearch(this.value)">
        <button type="button" class="search-clear" id="search-clear" aria-label="清除搜索" onmousedown="event.preventDefault()" ontouchstart="event.preventDefault()" onclick="clearSearch()">×</button>
      </div>
      <button type="button" class="search-cancel" id="search-cancel" onmousedown="event.preventDefault()" onclick="exitSearch()">取消</button>
    </div>
    <div class="period-bar" id="period-bar">
      <button class="period-chip active" data-p="all" onclick="setPeriod('all', this)">全部时间</button>
      <button class="period-chip" data-p="today" onclick="setPeriod('today', this)">今天</button>
      <button class="period-chip" data-p="week" onclick="setPeriod('week', this)">本周</button>
      <button class="period-chip" data-p="month" onclick="setPeriod('month', this)">本月</button>
      <button class="period-chip" data-p="year" onclick="setPeriod('year', this)">本年</button>
    </div>
    <div class="segmented" id="segmented">
      <div class="seg-thumb" id="seg-thumb"></div>
      <button class="active" data-i="0" onclick="setFilter('all', this)">全部</button>
      <button data-i="1" onclick="setFilter('收入', this)">收入</button>
      <button data-i="2" onclick="setFilter('支出', this)">支出</button>
    </div>
    <div class="chips" id="cat-bar"></div>
    <div class="group" id="bill-list"><div class="loading">加载中…</div></div>
  </div>
</div><!-- /home-side-list -->
</div><!-- /home-grid -->
</div>
</div>

<!-- ===== 设置页 ===== -->
<div class="page" id="page-settings">
<header class="nav" id="nav-settings">
  <div class="nav-bar" id="settings-nav-bar">
    <button type="button" class="nav-btn set-back" id="settings-back" onclick="closeSetPage()" style="display:none;visibility:hidden">‹ 返回</button>
    <div class="nav-title show" id="nav-title-settings">设置</div>
    <span style="min-width:64px"></span>
  </div>
  <div class="large-title" id="settings-large-title">
    <h1 id="settings-h1">设置</h1>
    <p class="large-sub" id="settings-sub">选择一项进行设置</p>
  </div>
</header>
<div class="scroll settings-page" id="settings-scroll">

  <!-- 主菜单 -->
  <div class="set-subpage active" id="set-root">
    <div class="set-section">
      <div class="set-section-title">常用</div>
      <div class="set-group">
        <div class="set-row" onclick="openSetPage('appearance')">
          <div class="set-icon blue">Aa</div>
          <div class="set-body"><div class="set-title">外观</div><div class="set-sub">主题 · 液态玻璃 · 强调色</div></div>
          <span class="set-chevron">›</span>
        </div>
        <div class="set-row" onclick="openSetPage('accounting')">
          <div class="set-icon green">¥</div>
          <div class="set-body"><div class="set-title">记账与货币</div><div class="set-sub">本位币 · 汇率 · 默认类型</div></div>
          <span class="set-chevron">›</span>
        </div>
        <div class="set-row" onclick="openSetPage('list')">
          <div class="set-icon orange">↕</div>
          <div class="set-body"><div class="set-title">列表与预算</div><div class="set-sub">排序 · 月度预算</div></div>
          <span class="set-chevron">›</span>
        </div>
        <div class="set-row" onclick="openSetPage('categories')">
          <div class="set-icon purple">＃</div>
          <div class="set-body"><div class="set-title">快捷分类</div><div class="set-sub">记一笔时的常用分类</div></div>
          <span class="set-chevron">›</span>
        </div>
      </div>
    </div>
    <div class="set-section">
      <div class="set-section-title">数据与工具</div>
      <div class="set-group">
        <div class="set-row" onclick="openSetPage('data')">
          <div class="set-icon blue">↑</div>
          <div class="set-body"><div class="set-title">数据管理</div><div class="set-sub">导入导出 · 清空</div></div>
          <span class="set-chevron">›</span>
        </div>
        <div class="set-row" onclick="openSetPage('ocr')">
          <div class="set-icon teal">▣</div>
          <div class="set-body"><div class="set-title">识图记账</div><div class="set-sub">OCR 文本解析入账</div></div>
          <span class="set-chevron">›</span>
        </div>
        <div class="set-row" onclick="openSetPage('guide')">
          <div class="set-icon gray">?</div>
          <div class="set-body"><div class="set-title">使用教程</div><div class="set-sub">安装 · 汇率 · 快捷指令</div></div>
          <span class="set-chevron">›</span>
        </div>
      </div>
    </div>
    <div class="set-section">
      <div class="set-section-title">关于</div>
      <div class="set-group">
        <div class="set-row" onclick="openSetPage('about')">
          <div class="set-icon blue">i</div>
          <div class="set-body"><div class="set-title">关于 YSBills</div><div class="set-sub">版本与环境</div></div>
          <span class="set-chevron">›</span>
        </div>
      </div>
    </div>
    <div class="set-footer">YSBills · 数据保存在本地 account.db<br>设置保存在 settings.json · 在 a-Shell 中运行</div>
  </div>

  <!-- 外观 -->
  <div class="set-subpage" id="set-appearance">
    <div class="set-section">
      <div class="set-section-title">主题</div>
      <div class="set-group">
        <div class="set-row static">
          <div class="set-icon blue">Aa</div>
          <div class="set-body"><div class="set-title">显示模式</div><div class="set-sub">跟随系统或手动选择</div></div>
        </div>
        <div class="set-row static" style="padding-top:0;padding-bottom:14px">
          <div class="opt-chips" id="theme-chips" style="width:100%"></div>
        </div>
      </div>
    </div>
    <div class="set-section">
      <div class="set-section-title">液态玻璃</div>
      <div class="set-group">
        <div class="set-row static">
          <div class="set-icon blue">◈</div>
          <div class="set-body">
            <div class="set-title">玻璃质感</div>
            <div class="set-sub" id="glass-level-desc">标准 · iOS 27 默认</div>
          </div>
          <span class="set-value" id="glass-level-val">50%</span>
        </div>
        <div class="set-row static" style="padding-top:0;padding-bottom:16px">
          <div class="glass-slider-wrap">
            <div class="glass-slider-labels">
              <span>清透</span>
              <span>标准</span>
              <span>磨砂</span>
            </div>
            <input type="range" class="glass-slider" id="glass-slider" min="0" max="100" step="5" value="50"
              oninput="previewGlassLevel(this.value)" onchange="setSetting('glass_level', Number(this.value))">
            <div class="glass-preview-bar">
              <span>控制层预览</span>
              <span class="glass-preview-pill">Liquid Glass</span>
            </div>
          </div>
        </div>
      </div>
    </div>
    <div class="set-section">
      <div class="set-section-title">主题颜色</div>
      <div class="set-group">
        <div class="set-row static">
          <div class="set-icon accent">●</div>
          <div class="set-body"><div class="set-title">强调色</div><div class="set-sub">按钮、选中态与加号</div></div>
        </div>
        <div class="set-row static" style="padding-top:0;padding-bottom:14px">
          <div class="accent-swatches" id="accent-swatches"></div>
        </div>
      </div>
    </div>
  </div>

  <!-- 记账与货币 -->
  <div class="set-subpage" id="set-accounting">
    <div class="set-section">
      <div class="set-section-title">货币</div>
      <div class="set-group">
        <div class="set-row static">
          <div class="set-icon green">¥</div>
          <div class="set-body"><div class="set-title">本位币</div><div class="set-sub">统计与结余按此币种汇总</div></div>
        </div>
        <div class="set-row static" style="padding-top:0;padding-bottom:14px">
          <div class="opt-chips" id="base-currency-chips" style="width:100%"></div>
        </div>
        <div class="set-row static">
          <div class="set-icon blue">¤</div>
          <div class="set-body"><div class="set-title">显示符号</div><div class="set-sub">可与本位币独立（仅影响外观）</div></div>
        </div>
        <div class="set-row static" style="padding-top:0;padding-bottom:14px">
          <div class="opt-chips" id="currency-chips" style="width:100%"></div>
        </div>
        <div class="set-row" onclick="refreshRates()">
          <div class="set-icon purple">↻</div>
          <div class="set-body"><div class="set-title">刷新汇率</div><div class="set-sub" id="rates-info">加载中…</div></div>
          <span class="set-chevron">›</span>
        </div>
      </div>
    </div>
    <div class="set-section">
      <div class="set-section-title">默认行为</div>
      <div class="set-group">
        <div class="set-row static">
          <div class="set-icon orange">±</div>
          <div class="set-body"><div class="set-title">默认类型</div><div class="set-sub">打开「记一笔」时的默认选项</div></div>
        </div>
        <div class="set-row static" style="padding-top:0;padding-bottom:14px">
          <div class="opt-chips" id="type-chips" style="width:100%"></div>
        </div>
        <div class="set-row static">
          <div class="set-icon purple">!</div>
          <div class="set-body">
            <div class="set-title">删除前确认</div>
            <div class="set-sub">关闭后点击删除将直接生效</div>
          </div>
          <label class="switch">
            <input type="checkbox" id="sw-confirm" onchange="toggleSetting('confirm_delete', this.checked)">
            <span class="switch-slider"></span>
          </label>
        </div>
      </div>
    </div>
  </div>

  <!-- 列表与预算 -->
  <div class="set-subpage" id="set-list">
    <div class="set-section">
      <div class="set-section-title">列表</div>
      <div class="set-group">
        <div class="set-row static">
          <div class="set-icon blue">↕</div>
          <div class="set-body"><div class="set-title">排序方式</div></div>
        </div>
        <div class="set-row static" style="padding-top:0;padding-bottom:14px">
          <div class="opt-chips" id="sort-chips" style="width:100%"></div>
        </div>
      </div>
    </div>
    <div class="set-section">
      <div class="set-section-title">预算</div>
      <div class="set-group">
        <div class="set-row static">
          <div class="set-icon orange">▣</div>
          <div class="set-body">
            <div class="set-title">月度支出预算</div>
            <div class="set-sub">0 表示不限制</div>
          </div>
        </div>
        <div class="set-row static" style="padding-top:0;padding-bottom:14px">
          <input class="form-field" id="budget-input" type="number" inputmode="decimal" placeholder="例如 5000"
            style="text-align:left;width:100%;padding:8px 0" onchange="saveBudget()" onblur="saveBudget()">
        </div>
      </div>
    </div>
  </div>

  <!-- 快捷分类 -->
  <div class="set-subpage" id="set-categories">
    <div class="set-section">
      <div class="set-section-title">常用分类</div>
      <div class="set-group">
        <div class="set-row static">
          <div class="set-body" style="width:100%">
            <div class="set-sub" style="margin-bottom:8px">记一笔时显示的常用分类，用逗号分隔</div>
            <input class="form-field" id="quick-cats" style="text-align:left;width:100%;padding:8px 0;font-size:15px"
              placeholder="餐饮,交通,学习…" onchange="saveQuickCats()" onblur="saveQuickCats()">
          </div>
        </div>
      </div>
    </div>
  </div>

  <!-- 数据 -->
  <div class="set-subpage" id="set-data">
    <div class="set-section">
      <div class="set-section-title">导入导出</div>
      <div class="set-group">
        <div class="set-row" onclick="doExport()">
          <div class="set-icon blue">↑</div>
          <div class="set-body"><div class="set-title">导出 CSV</div><div class="set-sub" id="export-path">export_bill.csv</div></div>
          <span class="set-chevron">›</span>
        </div>
        <div class="set-row" onclick="doImport()">
          <div class="set-icon green">↓</div>
          <div class="set-body"><div class="set-title">导入 CSV</div><div class="set-sub">读取同目录 export_bill.csv</div></div>
          <span class="set-chevron">›</span>
        </div>
        <div class="set-row" onclick="repeatLast()">
          <div class="set-icon orange">↻</div>
          <div class="set-body"><div class="set-title">重复上一笔</div><div class="set-sub">用最近一笔的内容再记一笔</div></div>
          <span class="set-chevron">›</span>
        </div>
      </div>
    </div>
    <div class="set-section">
      <div class="set-section-title">危险操作</div>
      <div class="set-group">
        <div class="set-row" onclick="confirmClear()">
          <div class="set-icon red">⌫</div>
          <div class="set-body"><div class="set-title">清空全部记录</div><div class="set-sub">不可恢复，请先导出</div></div>
          <span class="set-chevron">›</span>
        </div>
      </div>
    </div>
  </div>

  <!-- 识图 -->
  <div class="set-subpage" id="set-ocr">
    <div class="set-section">
      <div class="set-section-title">OCR</div>
      <div class="set-group">
        <div class="set-row" onclick="openOcr()">
          <div class="set-icon teal">▣</div>
          <div class="set-body"><div class="set-title">打开识图记账</div><div class="set-sub">粘贴 OCR 文本或读取收件箱</div></div>
          <span class="set-chevron">›</span>
        </div>
      </div>
    </div>
    <div class="set-section">
      <div class="set-section-title">说明</div>
      <div class="set-group">
        <div class="set-row static">
          <div class="set-body" style="width:100%">
            <div class="set-sub" style="line-height:1.5">使用 iOS 快捷指令提取截图文字，保存为 ocr_inbox.txt 后在此读取。详细步骤见「使用教程」。</div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <!-- 教程 -->
  <div class="set-subpage" id="set-guide">
    <div class="set-section">
      <div class="set-section-title">教程目录</div>
      <div class="set-group">
        <div class="set-row" onclick="openSetPage('g-install')">
          <div class="set-icon blue">1</div>
          <div class="set-body"><div class="set-title">安装为 a-Shell 命令</div><div class="set-sub">ysbills 启动</div></div>
          <span class="set-chevron">›</span>
        </div>
        <div class="set-row" onclick="openSetPage('g-gui')">
          <div class="set-icon green">2</div>
          <div class="set-body"><div class="set-title">图形界面怎么用</div><div class="set-sub">记账 · 筛选 · 编辑</div></div>
          <span class="set-chevron">›</span>
        </div>
        <div class="set-row" onclick="openSetPage('g-fx')">
          <div class="set-icon orange">3</div>
          <div class="set-body"><div class="set-title">多货币与汇率</div><div class="set-sub">本位币 · 实时换算</div></div>
          <span class="set-chevron">›</span>
        </div>
        <div class="set-row" onclick="openSetPage('g-ocr')">
          <div class="set-icon purple">4</div>
          <div class="set-body"><div class="set-title">快捷指令截图记账</div><div class="set-sub">OCR → 自动填单</div></div>
          <span class="set-chevron">›</span>
        </div>
        <div class="set-row" onclick="openSetPage('g-cli')">
          <div class="set-icon gray">5</div>
          <div class="set-body"><div class="set-title">命令行速查</div><div class="set-sub">add / list / stats …</div></div>
          <span class="set-chevron">›</span>
        </div>
        <div class="set-row" onclick="openSetPage('g-files')">
          <div class="set-icon teal">6</div>
          <div class="set-body"><div class="set-title">数据文件说明</div><div class="set-sub">db · json · csv</div></div>
          <span class="set-chevron">›</span>
        </div>
      </div>
    </div>
  </div>

  <!-- 教程详情页 -->
  <div class="set-subpage" id="set-g-install">
    <div class="set-section">
      <div class="set-section-title">安装</div>
      <div class="set-group"><div class="set-row static"><div class="set-body" style="width:100%"><div class="guide-body" style="display:block;padding:0;background:transparent">
        <p>在程序所在目录执行：</p>
        <pre>sh bills --install
export PATH="$HOME/Documents/bin:$PATH"</pre>
        <p>然后：</p>
        <pre>ysbills          # 打开图形界面
ysbills help     # 查看命令帮助</pre>
        <p>若重启后找不到命令，把上面的 <code>export PATH=...</code> 再执行一次。</p>
      </div></div></div></div>
    </div>
  </div>
  <div class="set-subpage" id="set-g-gui">
    <div class="set-section">
      <div class="set-section-title">界面</div>
      <div class="set-group"><div class="set-row static"><div class="set-body" style="width:100%"><div class="guide-body" style="display:block;padding:0;background:transparent">
        <p><b>记一笔</b>：点右下角蓝色 ＋</p>
        <p><b>编辑</b>：点列表中的某一条</p>
        <p><b>删除</b>：点条目右侧 ×，删除后几秒内可撤销</p>
        <p><b>筛选</b>：时间 + 收入/支出 + 分类 + 搜索</p>
        <p><b>预算</b>：设置「月度支出预算」后首页显示进度</p>
        <p><b>导航</b>：左下 Dock 切换「账目 / 设置」</p>
      </div></div></div></div>
    </div>
  </div>
  <div class="set-subpage" id="set-g-fx">
    <div class="set-section">
      <div class="set-section-title">汇率</div>
      <div class="set-group"><div class="set-row static"><div class="set-body" style="width:100%"><div class="guide-body" style="display:block;padding:0;background:transparent">
        <p>1. 选择<strong>本位币</strong>（统计、结余按此汇总）</p>
        <p>2. 记一笔时选择<strong>交易币种</strong>，输入金额后显示换算预览</p>
        <p>3. 入账锁定当时汇率，历史不随行情波动</p>
        <p>4. 「刷新汇率」强制更新（默认缓存约 1 小时）</p>
        <p>5. 「显示符号」仅影响界面符号</p>
      </div></div></div></div>
    </div>
  </div>
  <div class="set-subpage" id="set-g-ocr">
    <div class="set-section">
      <div class="set-section-title">OCR</div>
      <div class="set-group"><div class="set-row static"><div class="set-body" style="width:100%"><div class="guide-body" style="display:block;padding:0;background:transparent">
        <p>1. 快捷指令：截屏或选图</p>
        <p>2. 从输入提取文字</p>
        <p>3. 存储为同目录 <code>ocr_inbox.txt</code></p>
        <p>4. 设置 → 识图记账 → 读取收件箱</p>
        <pre>ysbills ocr
ysbills ocr-save</pre>
      </div></div></div></div>
    </div>
  </div>
  <div class="set-subpage" id="set-g-cli">
    <div class="set-section">
      <div class="set-section-title">命令</div>
      <div class="set-group"><div class="set-row static"><div class="set-body" style="width:100%"><div class="guide-body" style="display:block;padding:0;background:transparent">
        <pre>ysbills
ysbills add 28.5 -c 餐饮 -n 美团
ysbills add 12 -u USD -c 购物
ysbills list 20
ysbills stats
ysbills export
ysbills rates
ysbills help</pre>
      </div></div></div></div>
    </div>
  </div>
  <div class="set-subpage" id="set-g-files">
    <div class="set-section">
      <div class="set-section-title">文件</div>
      <div class="set-group"><div class="set-row static"><div class="set-body" style="width:100%"><div class="guide-body" style="display:block;padding:0;background:transparent">
        <p><code>account.db</code> — 账本数据库</p>
        <p><code>settings.json</code> — 主题、币种、预算等</p>
        <p><code>rates_cache.json</code> — 汇率缓存</p>
        <p><code>export_bill.csv</code> — 导出/导入 CSV</p>
        <p><code>ocr_inbox.txt</code> — OCR 收件箱</p>
      </div></div></div></div>
    </div>
  </div>

  <!-- 关于 -->
  <div class="set-subpage" id="set-about">
    <div class="set-section">
      <div class="set-section-title">信息</div>
      <div class="set-group">
        <div class="set-row static">
          <div class="set-icon blue">i</div>
          <div class="set-body"><div class="set-title">版本</div><div class="set-sub" id="set-version">—</div></div>
        </div>
        <div class="set-row static">
          <div class="set-icon green">#</div>
          <div class="set-body"><div class="set-title">记录数</div><div class="set-sub" id="set-count">—</div></div>
        </div>
        <div class="set-row static">
          <div class="set-icon purple">◉</div>
          <div class="set-body"><div class="set-title">运行环境</div><div class="set-sub" id="set-env">a-Shell</div></div>
        </div>
      </div>
    </div>
    <div class="set-footer">YSBills · 数据保存在本地 account.db<br>设置保存在 settings.json · 在 a-Shell 中运行</div>
  </div>

</div>
</div>

<div class="dock-wrap">
  <nav class="dock" id="dock">
    <div class="dock-thumb" id="dock-thumb"></div>
    <button class="dock-item active" id="tab-list" onclick="showPage('home')">
      <span class="dock-glyph">
        <svg viewBox="0 0 24 24"><path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"/></svg>
      </span>
      账目
    </button>
    <button class="dock-item" id="tab-settings" onclick="showPage('settings')">
      <span class="dock-glyph">
        <svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M12 1v2M12 21v2M4.2 4.2l1.4 1.4M18.4 18.4l1.4 1.4M1 12h2M21 12h2M4.2 19.8l1.4-1.4M18.4 5.6l1.4-1.4"/></svg>
      </span>
      设置
    </button>
  </nav>
  <div class="fab-stack">
    <button class="fab-secondary" id="fab-ocr" onclick="openOcr()" aria-label="识图记账" title="识图记账">
      <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7V5a1 1 0 0 1 1-1h2M20 7V5a1 1 0 0 0-1-1h-2M4 17v2a1 1 0 0 0 1 1h2M20 17v2a1 1 0 0 1-1 1h-2"/><circle cx="12" cy="12" r="3.2"/><path d="M5 12h2.5M16.5 12H19"/></svg>
    </button>
    <button class="fab" id="fab-add" onclick="openAdd()" aria-label="记一笔">＋</button>
  </div>
</div>

<div class="sheet-mask" id="mask" onclick="closeSheet()"></div>
<div class="sheet" id="sheet">
  <div class="sheet-nav">
    <button type="button" class="nav-btn cancel" id="btn-cancel" onclick="closeSheet()">取消</button>
    <div class="sheet-nav-title" id="sheet-title">记一笔</div>
    <button type="button" class="nav-btn done" id="btn-save" onclick="saveBill()">完成</button>
  </div>
  <div class="sheet-body">
    <div class="type-picker">
      <button class="type-option expend active" id="btn-expend" onclick="setType('支出')">↓ 支出</button>
      <button class="type-option income" id="btn-income" onclick="setType('收入')">↑ 收入</button>
    </div>
    <div class="form-section">
      <div class="form-row">
        <div class="form-label">金额</div>
        <input class="form-field" type="number" id="f-amount" placeholder="0.00" inputmode="decimal" step="0.01" oninput="updateFxPreview()">
      </div>
      <div class="form-row currency-row">
        <div class="currency-head">
          <div class="form-label">币种</div>
          <div class="currency-current" id="tx-currency-label">¥ CNY</div>
        </div>
        <div class="currency-strip-wrap">
          <div class="opt-chips" id="tx-currency-chips"></div>
        </div>
        <div id="fx-preview" class="fx-preview"></div>
      </div>
      <div class="form-row">
        <div class="form-label">分类</div>
        <input class="form-field" type="text" id="f-category" placeholder="必填" list="cat-list" oninput="syncCatSuggActive()">
        <datalist id="cat-list"></datalist>
      </div>
      <div class="form-row">
        <div class="form-label">备注</div>
        <input class="form-field" type="text" id="f-note" placeholder="可选">
      </div>
    </div>
    <div class="suggest" id="cat-sugg"></div>
    <button class="btn-block" onclick="saveBill()">保存记录</button>
  </div>
</div>


<div class="sheet-mask" id="ocr-mask" onclick="closeOcr()"></div>
<div class="sheet" id="ocr-sheet">
  <div class="sheet-nav">
    <button type="button" class="nav-btn cancel" id="btn-ocr-cancel" onclick="closeOcr()">取消</button>
    <div class="sheet-nav-title">识图记账</div>
    <button type="button" class="nav-btn done" id="btn-ocr-apply" onclick="applyOcrParse()">填入</button>
  </div>
  <div class="sheet-body">
    <div class="set-section-title" style="padding:0 0 8px">OCR 文本</div>
    <textarea id="ocr-text" placeholder="粘贴快捷指令识别的文字，或先由快捷指令写入 ocr_inbox.txt" style="width:100%;min-height:120px;border:none;border-radius:var(--r-md);padding:12px;font-size:15px;background:var(--card);color:var(--label);resize:vertical;outline:none"></textarea>
    <div style="display:flex;gap:8px;margin:12px 0 16px">
      <button class="btn-block" style="flex:1;height:44px;font-size:15px;background:var(--fill);color:var(--label)" onclick="loadOcrInbox()">读取收件箱</button>
      <button class="btn-block" style="flex:1;height:44px;font-size:15px" onclick="runOcrParse()">智能解析</button>
    </div>
    <div class="set-section-title" style="padding:0 0 8px">解析结果（可改）</div>
    <div class="form-section">
      <div class="form-row">
        <div class="form-label">类型</div>
        <div style="flex:1;text-align:right">
          <button type="button" class="opt-chip" id="ocr-type-expend" onclick="setOcrType('支出')">支出</button>
          <button type="button" class="opt-chip" id="ocr-type-income" onclick="setOcrType('收入')">收入</button>
        </div>
      </div>
      <div class="form-row">
        <div class="form-label">金额</div>
        <input class="form-field" type="number" id="ocr-amount" placeholder="0.00" inputmode="decimal" step="0.01">
      </div>
      <div class="form-row">
        <div class="form-label">分类</div>
        <input class="form-field" type="text" id="ocr-category" placeholder="分类">
      </div>
      <div class="form-row">
        <div class="form-label">币种</div>
        <input class="form-field" type="text" id="ocr-currency" placeholder="CNY">
      </div>
      <div class="form-row">
        <div class="form-label">备注</div>
        <input class="form-field" type="text" id="ocr-note" placeholder="可选">
      </div>
    </div>
    <div id="ocr-hints" style="font-size:13px;color:var(--label2);margin-bottom:12px;line-height:1.4"></div>
    <div id="ocr-confidence" style="font-size:13px;color:var(--label2);margin-bottom:16px"></div>
    <button class="btn-block" onclick="saveOcrBill()">确认记账</button>
    <div style="height:12px"></div>
    <div class="set-footer" style="padding:0">快捷指令：截图/照片 → 提取文字 → 存储为同目录 ocr_inbox.txt，然后点「读取收件箱」。</div>
  </div>
</div>

<div class="toast" id="toast"></div>
<div class="success-overlay" id="success"><div class="success-badge">✓</div></div>
<div class="alert-mask" id="alert-mask">
  <div class="alert-box">
    <div class="alert-content">
      <div class="alert-title" id="alert-title">提示</div>
      <div class="alert-message" id="alert-message"></div>
    </div>
    <div class="alert-actions" id="alert-actions"></div>
  </div>
</div>

<script>

/* 设备识别：iPhone / iPad */
function detectDevice() {
  var ua = navigator.userAgent || '';
  var platform = navigator.platform || '';
  var maxTouch = navigator.maxTouchPoints || 0;
  // iPadOS 13+ 桌面 UA，用触控点数区分
  var isIPad = /iPad/.test(ua) ||
    (platform === 'MacIntel' && maxTouch > 1) ||
    (/Macintosh/.test(ua) && maxTouch > 1);
  var isIPhone = /iPhone|iPod/.test(ua) && !isIPad;
  // 回退：大屏触控视为平板
  if (!isIPad && !isIPhone && maxTouch > 0 && Math.min(screen.width, screen.height) >= 768) {
    isIPad = true;
  }
  var root = document.documentElement;
  root.classList.remove('device-ipad', 'device-phone');
  root.classList.add(isIPad ? 'device-ipad' : 'device-phone');
  root.dataset.device = isIPad ? 'ipad' : 'iphone';
  return isIPad ? 'ipad' : 'iphone';
}
detectDevice();

// 可选：请求隐藏 a-Shell 导航栏（服务端默认关闭，避免闪退）
function requestHideChrome() {
  try { api('/chrome/hide'); } catch (e) {}
}

window.addEventListener('orientationchange', function() {
  setTimeout(detectDevice, 300);
});
window.addEventListener('resize', function() {
  // 旋转后可能变化
  clearTimeout(window._devResizeT);
  window._devResizeT = setTimeout(detectDevice, 200);
});

const API = location.pathname.replace(/\/?$/, '') + '/api';
const CAT_ICONS = {
  '餐饮':'🍜','吃饭':'🍜','美食':'🍜','交通':'🚗','打车':'🚕','地铁':'🚇',
  '学习':'📚','教育':'📚','购物':'🛍️','日用':'🧴','住房':'🏠','房租':'🏠',
  '娱乐':'🎮','电影':'🎬','工资':'💰','红包':'🧧','医疗':'💊','健身':'💪',
  '旅行':'✈️','通讯':'📱','水电':'💡','其他':'📌'
};
const THEMES = [
  { id: 'system', label: '跟随系统' },
  { id: 'light', label: '浅色' },
  { id: 'dark', label: '深色' },
];
const ACCENTS = [
  { id: 'blue',   label: '蓝色', main: '#007aff', light: '#64d2ff', mid: '#0a84ff' },
  { id: 'purple', label: '紫色', main: '#af52de', light: '#d4a0ff', mid: '#bf5af2' },
  { id: 'pink',   label: '粉色', main: '#ff2d55', light: '#ff6b8a', mid: '#ff375f' },
  { id: 'red',    label: '红色', main: '#ff3b30', light: '#ff6961', mid: '#ff453a' },
  { id: 'orange', label: '橙色', main: '#ff9500', light: '#ffb340', mid: '#ff9f0a' },
  { id: 'yellow', label: '黄色', main: '#ffcc00', light: '#ffd60a', mid: '#ffd60a' },
  { id: 'green',  label: '绿色', main: '#34c759', light: '#30d158', mid: '#30d158' },
  { id: 'mint',   label: '薄荷', main: '#00c7be', light: '#63e6e2', mid: '#00c7be' },
  { id: 'teal',   label: '青色', main: '#30b0c7', light: '#40c8e0', mid: '#40c8e0' },
  { id: 'indigo', label: '靛蓝', main: '#5856d6', light: '#7d7aff', mid: '#5e5ce6' },
];
const CURRENCIES = ['¥', '$', '€', '£', '₩', '₹'];

const SORTS = [
  { id: 'time_desc', label: '时间↓' },
  { id: 'time_asc', label: '时间↑' },
  { id: 'amount_desc', label: '金额↓' },
  { id: 'amount_asc', label: '金额↑' },
];
let bills = [], stats = {}, categories = [], settings = {};
let currentFilter = 'all', currentCat = '', currentType = '支出', searchQ = '', currentPeriod = 'all';
let lastDeleted = null, undoTimer = null;
let currentPage = 'home';
let editingId = null;
let ratesInfo = { base: 'CNY', rates: { CNY: 1 }, source: '', date: '' };
let currencyMeta = {};
let txCurrency = 'CNY';
let _alertResolve = null, _prevBalance = 0;

function catIcon(name) {
  if (CAT_ICONS[name]) return CAT_ICONS[name];
  for (const k of Object.keys(CAT_ICONS)) {
    if (name.includes(k) || k.includes(name)) return CAT_ICONS[k];
  }
  return '📝';
}

function money(n) {
  const c = (settings && settings.currency) || '¥';
  return c + Number(n).toFixed(2);
}
function baseCode() { return ((settings && settings.base_currency) || 'CNY').toUpperCase(); }
function baseSym() {
  const code = baseCode();
  if (currencyMeta[code] && currencyMeta[code].symbol) return currencyMeta[code].symbol;
  return (settings && settings.currency) || '¥';
}
function symOf(code) {
  code = (code || baseCode()).toUpperCase();
  return (currencyMeta[code] && currencyMeta[code].symbol) || code + ' ';
}
function rateToBase(code) {
  code = (code || baseCode()).toUpperCase();
  const base = baseCode();
  if (code === base) return 1;
  const rates = (ratesInfo && ratesInfo.rates) || {};
  const r = rates[code];
  if (r && r > 0) return 1 / r; // rates: 1 base = r code
  return 1;
}
function updateFxPreview() {
  const el = document.getElementById('fx-preview');
  if (!el) return;
  const amount = parseFloat(document.getElementById('f-amount').value) || 0;
  const rate = rateToBase(txCurrency);
  const base = baseCode();
  if (!amount) { el.textContent = ''; return; }
  if (txCurrency === base) {
    el.textContent = '本位币 ' + symOf(base) + amount.toFixed(2);
    return;
  }
  el.textContent = '≈ ' + symOf(base) + (amount * rate).toFixed(2) +
    '  （汇率 1 ' + txCurrency + ' = ' + rate.toFixed(4) + ' ' + base + '）';
}
function renderTxCurrencyChips() {
  const el = document.getElementById('tx-currency-chips');
  const lbl = document.getElementById('tx-currency-label');
  const meta = currencyMeta[txCurrency];
  if (lbl) {
    lbl.textContent = meta ? (meta.symbol + ' ' + txCurrency + ' · ' + meta.name) : txCurrency;
  }
  if (!el) return;
  const codes = Object.keys(currencyMeta).length ? Object.keys(currencyMeta) : ['CNY','USD','EUR','GBP','JPY','HKD'];
  el.innerHTML = codes.map(c => {
    const m = currencyMeta[c];
    const txt = m ? (m.symbol + ' ' + c) : c;
    return '<button type="button" class="opt-chip' + (txCurrency === c ? ' active' : '') +
      '" onclick="setTxCurrency(\'' + c + '\')">' + txt + '</button>';
  }).join('');
}
function setTxCurrency(c) {
  txCurrency = c;
  renderTxCurrencyChips();
  updateFxPreview();
}
async function refreshRates() {
  toast('正在刷新汇率…');
  try {
    const res = await api('/rates', { method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}' });
    if (res.ok && res.rates) {
      ratesInfo = res.rates;
      if (res.currency_meta) currencyMeta = res.currency_meta;
      renderSettingsUI();
      updateFxPreview();
      toast('汇率已更新 · ' + (ratesInfo.source || ''));
    } else toast(res.message || '刷新失败');
  } catch (e) { toast('网络错误'); }
}

function toast(msg, actionLabel, actionFn) {
  const t = document.getElementById('toast');
  t.innerHTML = '';
  const span = document.createElement('span');
  span.textContent = msg;
  t.appendChild(span);
  if (actionLabel && actionFn) {
    const btn = document.createElement('button');
    btn.className = 'toast-action';
    btn.textContent = actionLabel;
    btn.onclick = (e) => {
      e.stopPropagation();
      if (btn.disabled) return;
      btn.disabled = true;
      clearTimeout(t._timer);
      t.classList.remove('show');
      actionFn();
    };
    t.appendChild(btn);
  }
  t.classList.add('show');
  clearTimeout(t._timer);
  t._timer = setTimeout(() => t.classList.remove('show'), actionLabel ? 4000 : 1800);
}

function showSuccess() {
  const o = document.getElementById('success');
  o.classList.add('show');
  setTimeout(() => o.classList.remove('show'), 900);
}

function showAlert(title, message, buttons) {
  return new Promise(resolve => {
    _alertResolve = resolve;
    document.getElementById('alert-title').textContent = title || '提示';
    document.getElementById('alert-message').textContent = message || '';
    const actions = document.getElementById('alert-actions');
    actions.innerHTML = '';
    (buttons || [{text:'好', style:'default', value:true}]).forEach(b => {
      const btn = document.createElement('button');
      btn.className = 'alert-btn ' + (b.style || 'default');
      btn.textContent = b.text;
      btn.onclick = () => {
        document.getElementById('alert-mask').classList.remove('show');
        const r = _alertResolve; _alertResolve = null;
        if (r) r(b.value);
      };
      actions.appendChild(btn);
    });
    document.getElementById('alert-mask').classList.add('show');
  });
}

async function api(path, opts) {
  const r = await fetch(API + path, opts);
  return r.json();
}

function applyTheme(theme) {
  document.documentElement.classList.remove('theme-system', 'theme-light', 'theme-dark');
  document.documentElement.classList.add('theme-' + (theme || 'system'));
}

function applyAccent(accentId) {
  const a = ACCENTS.find(x => x.id === accentId) || ACCENTS[0];
  const root = document.documentElement;
  root.style.setProperty('--accent', a.main);
  root.style.setProperty('--accent-light', a.light);
  root.style.setProperty('--accent-mid', a.mid);
  root.style.setProperty('--accent-dark', a.mid);
  root.style.setProperty('--blue', a.main); // 兼容仍引用 --blue 的样式
  root.style.setProperty('--accent-soft', 'color-mix(in srgb, ' + a.main + ' 14%, transparent)');
  root.style.setProperty('--accent-glow', 'color-mix(in srgb, ' + a.main + ' 42%, transparent)');
  root.setAttribute('data-accent', a.id);
}

function applyGlassLevel(level) {
  const v = Math.max(0, Math.min(100, Number(level == null ? 50 : level)));
  const t = v / 100; // 0 = clear, 0.5 = default, 1 = tinted/frosted
  const root = document.documentElement;
  const alpha = (0.48 + t * 0.44).toFixed(2);         // 0.48 .. 0.92
  const alphaStrong = (0.66 + t * 0.30).toFixed(2);   // 0.66 .. 0.96
  const blur = Math.round(14 + t * 24) + 'px';        // 14px .. 38px
  const sat = Math.round(165 + t * 55) + '%';         // 165% .. 220%
  root.style.setProperty('--lg-alpha', alpha);
  root.style.setProperty('--lg-alpha-strong', alphaStrong);
  root.style.setProperty('--lg-blur', blur);
  root.style.setProperty('--lg-sat', sat);
  const valEl = document.getElementById('glass-level-val');
  const descEl = document.getElementById('glass-level-desc');
  const sliderEl = document.getElementById('glass-slider');
  if (valEl) valEl.textContent = v + '%';
  if (sliderEl && Number(sliderEl.value) !== v) sliderEl.value = v;
  if (descEl) {
    descEl.textContent = v <= 25 ? '清透 · 更通透' : (v >= 75 ? '磨砂 · 更柔和易读' : '标准 · iOS 27 默认');
  }
}

function previewGlassLevel(v) {
  applyGlassLevel(v);
}

function animateNumber(el, from, to, duration) {
  const start = performance.now();
  const diff = to - from;
  function frame(now) {
    const t = Math.min(1, (now - start) / duration);
    const ease = 1 - Math.pow(1 - t, 3);
    const v = from + diff * ease;
    el.textContent = money(v).replace(/[^\d.\-]/g, '') === String(v.toFixed(2))
      ? money(v)
      : ((settings.currency || '¥') + v.toFixed(2));
    // simpler:
    el.textContent = (settings.currency || '¥') + v.toFixed(2);
    if (t < 1) requestAnimationFrame(frame);
    else el.textContent = money(to);
  }
  requestAnimationFrame(frame);
}

function toggleGuide(id) {
  const panel = document.getElementById(id);
  const chev = document.getElementById('chev-' + id);
  if (!panel) return;
  const open = panel.classList.toggle('open');
  if (chev) chev.classList.toggle('open', open);
}

function renderSettingsUI() {
  applyGlassLevel(settings.glass_level != null ? settings.glass_level : 50);
  // theme chips
  document.getElementById('theme-chips').innerHTML = THEMES.map(t =>
    '<button class="opt-chip' + (settings.theme === t.id ? ' active' : '') +
    '" onclick="setSetting(\'theme\',\'' + t.id + '\')">' + t.label + '</button>'
  ).join('');
  // accent color dots
  const sw = document.getElementById('accent-swatches');
  if (sw) {
    const cur = settings.accent || 'blue';
    sw.innerHTML = ACCENTS.map(a =>
      '<button type="button" class="accent-dot' + (cur === a.id ? ' active' : '') +
      '" style="background:' + a.main + '" title="' + a.label +
      '" onclick="setSetting(\'accent\',\'' + a.id + '\')" aria-label="' + a.label + '"></button>'
    ).join('');
  }
  // base currency ISO
  const baseEl = document.getElementById('base-currency-chips');
  if (baseEl) {
    const codes = Object.keys(currencyMeta).length ? Object.keys(currencyMeta) : ['CNY','USD','EUR','GBP','JPY'];
    const curBase = baseCode();
    baseEl.innerHTML = codes.map(c =>
      '<button class="opt-chip' + (curBase === c ? ' active' : '') +
      '" onclick="setSetting(\'base_currency\',\'' + c + '\')">' +
      (currencyMeta[c] ? currencyMeta[c].symbol + ' ' + c : c) + '</button>'
    ).join('');
  }
  // display symbol
  document.getElementById('currency-chips').innerHTML = CURRENCIES.map(c =>
    '<button class="opt-chip' + (settings.currency === c ? ' active' : '') +
    '" onclick="setSetting(\'currency\',\'' + c + '\')">' + c + '</button>'
  ).join('');
  // rates info
  const ri = document.getElementById('rates-info');
  if (ri) {
    const src = ratesInfo.source || '未知';
    const dt = ratesInfo.updated_at || ratesInfo.date || '';
    ri.textContent = (ratesInfo.base || baseCode()) + ' · ' + src + (dt ? ' · ' + dt : '');
  }
  // default type
  document.getElementById('type-chips').innerHTML = ['支出','收入'].map(t =>
    '<button class="opt-chip' + (settings.default_type === t ? ' active' : '') +
    '" onclick="setSetting(\'default_type\',\'' + t + '\')">' + t + '</button>'
  ).join('');
  document.getElementById('sw-confirm').checked = !!settings.confirm_delete;
  document.getElementById('quick-cats').value = (settings.quick_categories || []).join('、');
  document.getElementById('set-count').textContent = (stats.count || 0) + ' 笔';
  document.getElementById('set-version').textContent = settings._version || '1.5.0';
  document.getElementById('set-env').textContent =
    ((navigator.userAgent.includes('a-Shell') || true) ? 'a-Shell' : 'Web') + ' · ' + ((document.documentElement.dataset.device === 'ipad') ? 'iPad' : 'iPhone');
  const sortEl = document.getElementById('sort-chips');
  if (sortEl) {
    sortEl.innerHTML = SORTS.map(s =>
      '<button class="opt-chip' + (settings.sort_by === s.id ? ' active' : '') +
      '" onclick="setSetting(\'sort_by\',\'' + s.id + '\')">' + s.label + '</button>'
    ).join('');
  }
  const bi = document.getElementById('budget-input');
  if (bi) bi.value = settings.month_budget > 0 ? settings.month_budget : '';
}

async function saveBudget() {
  const v = parseFloat(document.getElementById('budget-input').value) || 0;
  await setSetting('month_budget', Math.max(0, v));
}

async function setSetting(key, value) {
  try {
    const res = await api('/settings', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ [key]: value })
    });
    if (res.ok) {
      settings = res.settings || settings;
      if (key === 'theme') applyTheme(settings.theme);
      if (key === 'accent') applyAccent(settings.accent || 'blue');
      if (key === 'glass_level') applyGlassLevel(settings.glass_level != null ? settings.glass_level : 50);
      if (res.rates) ratesInfo = res.rates;
      renderSettingsUI();
      if (key === 'currency' || key === 'sort_by' || key === 'month_budget' || key === 'base_currency' || key === 'accent') {
        if (key === 'base_currency') {
          txCurrency = baseCode();
          renderTxCurrencyChips();
        }
        render(false);
      }
      toast('已保存');
    } else toast(res.message || '保存失败');
  } catch (e) { toast('网络错误'); }
}

async function toggleSetting(key, value) {
  await setSetting(key, value);
}

async function saveQuickCats() {
  const raw = document.getElementById('quick-cats').value || '';
  const list = raw.split(/[,，、\s]+/).map(s => s.trim()).filter(Boolean);
  if (!list.length) return;
  await setSetting('quick_categories', list);
}

async function confirmClear() {
  const ok = await showAlert('清空全部记录', '将删除所有记账数据，且无法恢复。建议先导出 CSV。', [
    { text: '取消', style: 'cancel', value: false },
    { text: '全部删除', style: 'destructive', value: true }
  ]);
  if (!ok) return;
  const ok2 = await showAlert('再次确认', '真的要清空吗？', [
    { text: '取消', style: 'cancel', value: false },
    { text: '确认清空', style: 'destructive', value: true }
  ]);
  if (!ok2) return;
  try {
    const res = await api('/clear', { method: 'POST' });
    if (res.ok) {
      toast('已清空 ' + (res.deleted || 0) + ' 条');
      await 
/* Unified Swipe-Back Navigation Engine (a-Shell WKWebView tested pattern)
   - Single gesture handler (no competing touch listeners).
   - Uses inline style.setProperty('transform', ..., 'important') so NO CSS rule can block it.
   - Lazy lookup for #swipe-back-pill (always resolves after DOM is parsed).
   - Supports left-edge, center, AND right-side right-swipe to go back on:
     '记一笔' (#sheet), '识图记账' (#ocr-sheet), Settings subpages, and Settings root. */
(function initUnifiedSwipeBack() {
  var startX = 0, startY = 0, lastX = 0, startT = 0;
  var tracking = false, locked = false, busy = false;
  var targetType = '', targetEl = null;

  function getPill() {
    return document.getElementById('swipe-back-pill');
  }

  function isExcluded(el) {
    if (!el || !el.closest) return false;
    return !!el.closest('input, textarea, select, .glass-slider, #tx-currency-chips, .chips, .period-bar');
  }

  function resolveTarget() {
    var sheet = document.getElementById('sheet');
    if (sheet && sheet.classList.contains('show')) {
      return { type: 'sheet', el: sheet };
    }
    var ocrSheet = document.getElementById('ocr-sheet');
    if (ocrSheet && ocrSheet.classList.contains('show')) {
      return { type: 'ocr', el: ocrSheet };
    }
    var sp = document.getElementById('page-settings');
    if (sp && (sp.classList.contains('active') || (typeof currentPage !== 'undefined' && currentPage === 'settings'))) {
      var activeSub = sp.querySelector('.set-subpage.active');
      if (activeSub && activeSub.id !== 'set-root') {
        return { type: 'set-sub', el: activeSub };
      }
      return { type: 'settings-root', el: sp };
    }
    return null;
  }

  function setTx(el, tx, important) {
    if (!el) return;
    if (tx === null) {
      el.style.removeProperty('transform');
      el.style.removeProperty('-webkit-transform');
      el.style.removeProperty('transition');
      el.style.removeProperty('--swipe-tx');
      return;
    }
    if (important) {
      el.style.setProperty('transform', tx, 'important');
      el.style.setProperty('-webkit-transform', tx, 'important');
    } else {
      el.style.setProperty('transform', tx);
      el.style.setProperty('-webkit-transform', tx);
    }
  }

  function hidePill() {
    var pill = getPill();
    if (!pill) return;
    pill.classList.remove('visible');
    pill.style.opacity = '0';
    pill.style.transform = 'translate3d(-16px, -50%, 0) scale(0.8)';
  }

  window.addEventListener('touchstart', function(e) {
    if (busy || !e.touches || e.touches.length !== 1) return;
    if (isExcluded(e.target)) return;
    var target = resolveTarget();
    if (!target) return;
    var t = e.touches[0];
    startX = t.clientX;
    startY = t.clientY;
    lastX = startX;
    startT = Date.now();
    targetType = target.type;
    targetEl = target.el;
    tracking = true;
    locked = false;
  }, { passive: true, capture: true });

  window.addEventListener('touchmove', function(e) {
    if (!tracking || !targetEl || !e.touches || !e.touches.length) return;
    var t = e.touches[0];
    var dx = t.clientX - startX;
    var dy = t.clientY - startY;
    lastX = t.clientX;

    if (!locked) {
      if (Math.abs(dy) > 12 && Math.abs(dy) >= Math.abs(dx)) {
        tracking = false;
        return;
      }
      if (dx >= 10 && dx > Math.abs(dy) * 1.25) {
        locked = true;
        targetEl.style.setProperty('transition', 'none', 'important');
        targetEl.classList.add('swipe-dragging');
      } else {
        return;
      }
    }

    if (e.cancelable) e.preventDefault();

    var moveX = Math.max(0, dx);
    setTx(targetEl, 'translate3d(' + moveX.toFixed(1) + 'px, 0, 0)', true);

    var pill = getPill();
    if (pill) {
      var p = Math.min(1, moveX / 84);
      pill.classList.add('visible');
      pill.style.opacity = (0.35 + p * 0.65).toFixed(2);
      pill.style.transform = 'translate3d(' + (-10 + p * 22).toFixed(1) + 'px, -50%, 0) scale(' + (0.82 + p * 0.22).toFixed(2) + ')';
    }
  }, { passive: false, capture: true });

  function finishSwipe() {
    if (!tracking) return;
    tracking = false;
    var el = targetEl;
    var type = targetType;
    targetEl = null;
    if (!locked || !el) {
      hidePill();
      return;
    }
    locked = false;
    var dx = Math.max(0, lastX - startX);
    var dt = Math.max(1, Date.now() - startT);
    var vx = dx / dt;
    var w = window.innerWidth || 390;
    var shouldBack = dx > Math.min(82, w * 0.22) || (dx > 36 && vx > 0.30);
    hidePill();
    busy = true;
    el.style.setProperty('transition', 'transform 0.22s cubic-bezier(0.22, 1, 0.36, 1)', 'important');

    if (shouldBack) {
      setTx(el, 'translate3d(' + w + 'px, 0, 0)', true);
      setTimeout(function() {
        el.classList.remove('swipe-dragging');
        setTx(el, null, false);
        if (type === 'sheet') {
          closeSheet();
        } else if (type === 'ocr') {
          closeOcr();
        } else if (type === 'set-sub') {
          closeSetPage();
        } else if (type === 'settings-root') {
          showPage('home');
        }
        busy = false;
      }, 220);
    } else {
      setTx(el, 'translate3d(0px, 0, 0)', true);
      setTimeout(function() {
        el.classList.remove('swipe-dragging');
        setTx(el, null, false);
        busy = false;
      }, 220);
    }
  }

  window.addEventListener('touchend', finishSwipe, { passive: true, capture: true });
  window.addEventListener('touchcancel', finishSwipe, { passive: true, capture: true });
})();

load(true);
      renderSettingsUI();
    } else toast(res.message || '失败');
  } catch (e) { toast('网络错误'); }
}


const SET_PAGE_META = {
  root: { title: '设置', sub: '选择一项进行设置', back: false },
  appearance: { title: '外观', sub: '主题与强调色', back: 'root' },
  accounting: { title: '记账与货币', sub: '本位币 · 汇率 · 默认', back: 'root' },
  list: { title: '列表与预算', sub: '排序与月度预算', back: 'root' },
  categories: { title: '快捷分类', sub: '记一笔常用分类', back: 'root' },
  data: { title: '数据管理', sub: '导入导出与清空', back: 'root' },
  ocr: { title: '识图记账', sub: 'OCR 解析入账', back: 'root' },
  guide: { title: '使用教程', sub: '分步说明', back: 'root' },
  about: { title: '关于', sub: '版本与环境', back: 'root' },
  'g-install': { title: '安装命令', sub: 'a-Shell', back: 'guide' },
  'g-gui': { title: '图形界面', sub: '怎么用', back: 'guide' },
  'g-fx': { title: '多货币', sub: '汇率说明', back: 'guide' },
  'g-ocr': { title: '截图记账', sub: '快捷指令', back: 'guide' },
  'g-cli': { title: '命令行', sub: '速查', back: 'guide' },
  'g-files': { title: '数据文件', sub: '说明', back: 'guide' }
};
let currentSetPage = 'root';
let setPageStack = ['root'];

function openSetPage(id) {
  if (!SET_PAGE_META[id]) return;
  const pages = document.querySelectorAll('.set-subpage');
  pages.forEach(function(el) { el.classList.remove('active'); });
  const target = document.getElementById('set-' + id);
  if (!target) return;
  target.classList.remove('pop-back');
  void target.offsetWidth;
  target.classList.add('active');
  currentSetPage = id;
  if (setPageStack[setPageStack.length - 1] !== id) setPageStack.push(id);
  applySetHeader(id);
  const sc = document.getElementById('settings-scroll');
  if (sc) sc.scrollTop = 0;
  if (id !== 'root') renderSettingsUI();
}

function closeSetPage() {
  const meta = SET_PAGE_META[currentSetPage];
  const back = (meta && meta.back) || 'root';
  setPageStack.pop();
  const pages = document.querySelectorAll('.set-subpage');
  pages.forEach(function(el) { el.classList.remove('active'); });
  const target = document.getElementById('set-' + back);
  if (target) {
    target.classList.remove('pop-back');
    void target.offsetWidth;
    target.classList.add('active', 'pop-back');
  }
  currentSetPage = back;
  applySetHeader(back);
  const sc = document.getElementById('settings-scroll');
  if (sc) sc.scrollTop = 0;
}

function applySetHeader(id) {
  const meta = SET_PAGE_META[id] || SET_PAGE_META.root;
  const backBtn = document.getElementById('settings-back');
  const title = document.getElementById('nav-title-settings');
  const h1 = document.getElementById('settings-h1');
  const sub = document.getElementById('settings-sub');
  if (backBtn) {
    if (meta.back) {
      backBtn.style.display = '';
      backBtn.style.visibility = 'visible';
      const parent = SET_PAGE_META[meta.back];
      backBtn.textContent = '‹ ' + (parent ? parent.title : '返回');
    } else {
      backBtn.style.display = 'none';
      backBtn.style.visibility = 'hidden';
    }
  }
  if (title) title.textContent = meta.title;
  if (h1) h1.textContent = meta.title;
  if (sub) sub.textContent = meta.sub || '';
}


function moveDockThumb(name) {
  const dock = document.getElementById('dock');
  const thumb = document.getElementById('dock-thumb');
  const tab = document.getElementById(name === 'settings' ? 'tab-settings' : 'tab-list');
  if (!dock || !thumb || !tab) return;

  // Measure the real positions after CSS layout instead of assuming that
  // --dock-slot, gap and padding add up to the same values on every device.
  const x = tab.offsetLeft - thumb.offsetLeft;
  const width = tab.getBoundingClientRect().width;
  thumb.style.width = width + 'px';
  thumb.style.webkitTransform = 'translate3d(' + x + 'px,0,0) scaleX(1.06)';
  thumb.style.transform = 'translate3d(' + x + 'px,0,0) scaleX(1.06)';
  clearTimeout(window._dockThumbStretchT);
  window._dockThumbStretchT = setTimeout(function() {
    thumb.style.webkitTransform = 'translate3d(' + x + 'px,0,0) scaleX(1)';
    thumb.style.transform = 'translate3d(' + x + 'px,0,0) scaleX(1)';
  }, 150);
}

let _pageSwitching = false;
function showPage(name) {
  if (name === currentPage) return;
  // 不长时间锁死输入：可立刻再点另一侧（interruptible）
  if (_pageSwitching) return;
  _pageSwitching = true;
  setTimeout(function(){ _pageSwitching = false; }, 180);
  const prev = currentPage;
  const goingSettings = name === 'settings';
  const home = document.getElementById('page-home');
  const settingsPage = document.getElementById('page-settings');
  const fromEl = prev === 'home' ? home : settingsPage;
  const toEl = goingSettings ? settingsPage : home;

  // 离场
  fromEl.classList.remove('active', 'enter-left', 'enter-right', 'leave-left', 'leave-right', 'page-settings-anim');
  fromEl.classList.add(goingSettings ? 'leave-left' : 'leave-right');

  // Dock：与点击同帧更新，滑块用 CSS transition 平滑跟过去
  document.getElementById('tab-list').classList.toggle('active', name === 'home');
  document.getElementById('tab-settings').classList.toggle('active', name === 'settings');
  moveDockThumb(name);
  const activeTab = document.getElementById(name === 'home' ? 'tab-list' : 'tab-settings');
  if (activeTab) {
    activeTab.classList.remove('tap-pulse');
    void activeTab.offsetWidth;
    activeTab.classList.add('tap-pulse');
  }

  // 入场（与 leave 动画 300ms 对齐）
  setTimeout(() => {
    fromEl.classList.remove('leave-left', 'leave-right');
    fromEl.classList.remove('active');
    fromEl.style.display = 'none';

    toEl.style.display = 'block';
    toEl.classList.add('active');
    toEl.classList.remove('enter-left', 'enter-right', 'leave-left', 'leave-right');
    void toEl.offsetWidth;
    toEl.classList.add(goingSettings ? 'enter-right' : 'enter-left');
    if (goingSettings) {
      toEl.classList.add('page-settings-anim');
      currentSetPage = 'root';
      setPageStack = ['root'];
      document.querySelectorAll('.set-subpage').forEach(function(el){ el.classList.remove('active'); });
      var root = document.getElementById('set-root');
      if (root) root.classList.add('active');
      applySetHeader('root');
      renderSettingsUI();
    }
    currentPage = name;
    window.scrollTo(0, 0);
  }, 210);

  closeSheet();
}

let _stateSig = '';
let _loadSeq = 0;
async function load(animate) {
  const seq = ++_loadSeq;
  try {
    const data = await api('/state');
    if (seq !== _loadSeq) return; // 丢弃过期响应，防抖竞态
    const sig = String((data.bills || []).length) + '|' + (data.stats && data.stats.count) + '|' +
      (data.stats && data.stats.balance) + '|' + (data.stats && data.stats.month_expend) + '|' +
      ((data.settings && data.settings.accent) || '') + '|' + ((data.settings && data.settings.theme) || '');
    const changed = sig !== _stateSig;
    _stateSig = sig;
    bills = data.bills || [];
    stats = data.stats || {};
    categories = data.categories || [];
    if (data.settings) {
      settings = data.settings;
      applyTheme(settings.theme);
      applyAccent(settings.accent || 'blue');
      applyGlassLevel(settings.glass_level != null ? settings.glass_level : 50);
    }
    if (data.rates) ratesInfo = data.rates;
    if (data.currency_meta) currencyMeta = data.currency_meta;
    if (!txCurrency) txCurrency = baseCode();
    // 静默轮询且数据未变：跳过重绘
    if (animate === false && !changed) return;
    render(animate !== false);
    if (currentPage === 'settings') renderSettingsUI();
    const src = (ratesInfo && ratesInfo.source) || '';
    if (animate !== false && (!src || src.indexOf('stale') >= 0 || src === 'pending')) {
      refreshRatesSilent();
    }
  } catch (e) {
    document.getElementById('bill-list').innerHTML =
      '<div class="empty"><div class="empty-icon">!</div><div class="empty-title">无法连接</div><div class="empty-desc">请确认服务仍在运行</div></div>';
  }
}

async function refreshRatesSilent() {
  try {
    const res = await api('/rates', { method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}' });
    if (res.ok && res.rates) {
      ratesInfo = res.rates;
      if (res.currency_meta) currencyMeta = res.currency_meta;
      if (currentPage === 'settings') renderSettingsUI();
    }
  } catch (e) {}
}

function dayLabel(dateStr) {
  if (!dateStr || dateStr.length < 10) return '未知日期';
  const d = dateStr.slice(0, 10);
  const today = new Date();
  const ymd = (dt) => dt.getFullYear() + '-' + String(dt.getMonth()+1).padStart(2,'0') + '-' + String(dt.getDate()).padStart(2,'0');
  if (d === ymd(today)) return '今天';
  const yest = new Date(today); yest.setDate(yest.getDate() - 1);
  if (d === ymd(yest)) return '昨天';
  const parts = d.split('-');
  return parts[1] + '月' + parts[2] + '日';
}

function periodStart(period) {
  const now = new Date();
  const y = now.getFullYear(), m = now.getMonth(), d = now.getDate();
  const pad = n => String(n).padStart(2,'0');
  if (period === 'today') return y + '-' + pad(m+1) + '-' + pad(d);
  if (period === 'month') return y + '-' + pad(m+1);
  if (period === 'year') return String(y);
  if (period === 'week') {
    const day = (now.getDay() + 6) % 7; // Mon=0
    const mon = new Date(y, m, d - day);
    return mon.getFullYear() + '-' + pad(mon.getMonth()+1) + '-' + pad(mon.getDate());
  }
  return '';
}

function getFiltered() {
  let list = bills.slice();
  if (currentFilter !== 'all') list = list.filter(b => b.type === currentFilter);
  if (currentCat) list = list.filter(b => b.category === currentCat);
  if (currentPeriod && currentPeriod !== 'all') {
    const prefix = periodStart(currentPeriod);
    if (currentPeriod === 'week') {
      list = list.filter(b => (b.created_at || '') >= prefix);
    } else {
      list = list.filter(b => (b.created_at || '').indexOf(prefix) === 0);
    }
  }
  if (searchQ) {
    const q = searchQ.toLowerCase();
    list = list.filter(b =>
      (b.category || '').toLowerCase().includes(q) ||
      (b.note || '').toLowerCase().includes(q)
    );
  }
  const sort = settings.sort_by || 'time_desc';
  list.sort((a, b) => {
    if (sort === 'amount_desc') return (b.amount_base || b.amount || 0) - (a.amount_base || a.amount || 0);
    if (sort === 'amount_asc') return (a.amount_base || a.amount || 0) - (b.amount_base || b.amount || 0);
    if (sort === 'time_asc') return (a.created_at || '').localeCompare(b.created_at || '') || (a.id - b.id);
    return (b.created_at || '').localeCompare(a.created_at || '') || (b.id - a.id);
  });
  return list;
}

function render(doAnim) {
  const bal = stats.balance || 0;
  const el = document.getElementById('s-balance');
  const cur = settings.currency || '¥';
  if (doAnim && _prevBalance !== bal) {
    const start = performance.now();
    const from = _prevBalance, diff = bal - from;
    function frame(now) {
      const t = Math.min(1, (now - start) / 420);
      const ease = 1 - Math.pow(1 - t, 3);
      el.textContent = cur + (from + diff * ease).toFixed(2);
      if (t < 1) requestAnimationFrame(frame);
      else el.textContent = cur + bal.toFixed(2);
    }
    requestAnimationFrame(frame);
    el.classList.remove('flash'); void el.offsetWidth; el.classList.add('flash');
  } else {
    el.textContent = cur + bal.toFixed(2);
  }
  _prevBalance = bal;
  el.className = 'hero-balance ' + (bal >= 0 ? 'pos' : 'neg');

  document.getElementById('s-income').textContent = cur + (stats.income || 0).toFixed(2);
  document.getElementById('s-expend').textContent = cur + (stats.expend || 0).toFixed(2);
  document.getElementById('m-income').textContent = cur + (stats.month_income || 0).toFixed(2);
  document.getElementById('m-expend').textContent = cur + (stats.month_expend || 0).toFixed(2);
  const we = document.getElementById('w-expend');
  if (we) we.textContent = cur + (stats.week_expend || 0).toFixed(2);
  const te = document.getElementById('today-expend');
  if (te) te.textContent = cur + (stats.today_expend || 0).toFixed(2);
  const da = document.getElementById('daily-avg');
  if (da) da.textContent = cur + (stats.daily_avg || 0).toFixed(2);
  const tc = document.getElementById('today-count');
  if (tc) tc.textContent = String(stats.today_count || 0);


  // 预算进度
  const budget = Number(settings.month_budget) || 0;
  const bw = document.getElementById('budget-wrap');
  if (bw) {
    if (budget > 0) {
      bw.style.display = '';
      const used = stats.month_expend || 0;
      const pct = Math.min(100, (used / budget) * 100);
      const bar = document.getElementById('budget-bar');
      bar.style.width = pct + '%';
      bar.style.background = pct >= 100 ? 'var(--red)' : (pct >= 80 ? 'var(--orange)' : 'var(--blue)');
      document.getElementById('budget-label').textContent =
        cur + used.toFixed(0) + ' / ' + cur + budget.toFixed(0) + '（' + pct.toFixed(0) + '%）';
    } else {
      bw.style.display = 'none';
    }
  }

  // 分类占比
  const tops = stats.top_categories || [];
  const tw = document.getElementById('top-cats-wrap');
  if (tw) {
    if (tops.length) {
      tw.style.display = '';
      const maxAmt = Math.max(...tops.map(t => t.amount)) || 1;
      const colors = ['#007aff','#34c759','#ff9500','#ff3b30','#af52de','#5ac8fa','#ff2d55','#8e8e93'];
      document.getElementById('top-cats').innerHTML = tops.map((t, i) => {
        const pct = Math.round((t.amount / maxAmt) * 100);
        return '<div class="bar-row" onclick="setCatFromTop(\'' + esc(t.category) + '\')">' +
          '<div class="bar-name">' + catIcon(t.category) + ' ' + esc(t.category) + '</div>' +
          '<div class="bar-track"><div class="bar-fill" style="width:' + pct + '%;background:' + colors[i % colors.length] + '"></div></div>' +
          '<div class="bar-val">' + cur + Number(t.amount).toFixed(0) + '</div></div>';
      }).join('');
    } else {
      tw.style.display = 'none';
    }
  }

  let chips = '<div class="chip' + (currentCat === '' ? ' active' : '') + '" onclick="setCat(\'\',this)">全部</div>';
  categories.forEach(c => {
    chips += '<div class="chip' + (currentCat === c ? ' active' : '') + '" onclick="setCat(\'' + esc(c) + '\',this)">' + catIcon(c) + ' ' + esc(c) + '</div>';
  });
  document.getElementById('cat-bar').innerHTML = chips;

  const defaults = settings.quick_categories || ['餐饮','交通','学习','购物','住房','娱乐','工资','红包','日用','医疗'];
  const all = [...new Set([...defaults, ...categories])];
  document.getElementById('cat-sugg').innerHTML = all.map(c =>
    '<span data-cat="' + esc(c) + '" onclick="pickCat(\'' + esc(c) + '\')">' + catIcon(c) + ' ' + esc(c) + '</span>'
  ).join('');
  syncCatSuggActive();
  document.getElementById('cat-list').innerHTML = all.map(c => '<option value="' + esc(c) + '">').join('');

  const filtered = getFiltered();
  document.getElementById('list-count').textContent = filtered.length ? filtered.length + ' 笔' : '';

  const list = document.getElementById('bill-list');
  if (!filtered.length) {
    list.innerHTML = '<div class="empty"><div class="empty-icon">–</div><div class="empty-title">暂无记录</div><div class="empty-desc">' +
      (searchQ ? '没有匹配的结果' : '点右下角 ＋ 开始记账') + '</div></div>';
    return;
  }

  const sort = settings.sort_by || 'time_desc';
  const byAmount = sort.indexOf('amount') === 0;
  let html = '', delay = 0;

  function cellHtml(b, idx, showDate) {
    const isIn = b.type === '收入';
    const sign = isIn ? '+' : '−';
    const time = b.created_at && b.created_at.length >= 16 ? b.created_at.slice(11, 16) : '';
    const dateBit = showDate && b.created_at ? dayLabel(b.created_at) + ' ' : '';
    const note = b.note ? ' · ' + esc(b.note) : '';
    const animStyle = (doAnim && delay < 8) ? 'animation:fadeUp 0.28s ' + (delay * 0.018) + 's var(--spring) both' : '';
    delay++;
    return '<div class="cell' + (idx === 0 ? ' first' : '') + '" data-id="' + b.id + '" style="' + animStyle + '" onclick="openEdit(' + b.id + ')">' +
      '<div class="cell-icon ' + (isIn ? 'income' : 'expend') + '">' + catIcon(b.category) + '</div>' +
      '<div class="cell-body"><div class="cell-title">' + esc(b.category) + note + '</div>' +
      '<div class="cell-sub">' + dateBit + time + '</div></div>' +
      '<div class="cell-trailing"><div class="cell-amount ' + (isIn ? 'income' : '') + '">' +
      sign + symOf(b.currency) + Number(b.amount).toFixed(2) + '</div>' +
      ((b.currency || baseCode()) !== baseCode() ?
        '<div class="cell-sub">≈ ' + cur + Number(b.amount_base != null ? b.amount_base : b.amount).toFixed(2) + '</div>' : '') +
      '</div>' +
      '<button class="cell-delete" onclick="event.stopPropagation();delBill(' + b.id + ', this)">×</button></div>';
  }

  if (byAmount) {
    filtered.forEach((b, idx) => { html += cellHtml(b, idx, true); });
  } else {
    const groups = {};
    filtered.forEach(b => {
      const key = (b.created_at || '').slice(0, 10) || 'unknown';
      (groups[key] = groups[key] || []).push(b);
    });
    Object.keys(groups).forEach(key => {
      html += '<div class="day-header">' + dayLabel(key) + '</div>';
      groups[key].forEach((b, idx) => { html += cellHtml(b, idx, false); });
    });
  }
  list.innerHTML = html;
}

function esc(s) {
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
    .replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}

function setPeriod(p, el) {
  keepSearchAlive();
  currentPeriod = p;
  document.querySelectorAll('.period-chip').forEach(b => b.classList.remove('active'));
  if (el) el.classList.add('active');
  render(true);
}

function moveSegThumb(el) {
  var thumb = document.getElementById('seg-thumb');
  var seg = document.getElementById('segmented');
  if (!thumb || !seg || !el) return;
  var x = el.offsetLeft - 3;
  var width = el.getBoundingClientRect().width;
  thumb.style.width = width + 'px';
  thumb.style.webkitTransform = 'translate3d(' + x + 'px,0,0) scaleX(1.06)';
  thumb.style.transform = 'translate3d(' + x + 'px,0,0) scaleX(1.06)';
  clearTimeout(window._segThumbStretchT);
  window._segThumbStretchT = setTimeout(function() {
    thumb.style.webkitTransform = 'translate3d(' + x + 'px,0,0) scaleX(1)';
    thumb.style.transform = 'translate3d(' + x + 'px,0,0) scaleX(1)';
  }, 150);
}
function setFilter(f, el) {
  keepSearchAlive();
  currentFilter = f;
  document.querySelectorAll('.segmented button').forEach(b => b.classList.remove('active'));
  el.classList.add('active');
  moveSegThumb(el);
  render(true);
}
function setCat(c, el) {
  keepSearchAlive();
  currentCat = c;
  document.querySelectorAll('.chips .chip').forEach(b => b.classList.remove('active'));
  el.classList.add('active');
  render(true);
}
let _searchTimer = null;
let _searchAnimTimer = null;
let _preSearchScrollTop = 0;
let _searchWasActive = false;
let _searchKeepAliveUntil = 0;

function keepSearchAlive() {
  if (document.body.classList.contains('search-active')) {
    _searchKeepAliveUntil = Date.now() + 600;
  }
}

(function bindSearchKeepAlive() {
  const onDown = function(e) {
    if (!document.body.classList.contains('search-active')) return;
    if (e.target && e.target.closest && e.target.closest('#search-wrap, #period-bar, #segmented, #cat-bar, #bill-list')) {
      keepSearchAlive();
    }
  };
  document.addEventListener('pointerdown', onDown, true);
  document.addEventListener('touchstart', onDown, true);
  document.addEventListener('mousedown', onDown, true);
})();

function syncSearchClearUI(val) {
  const wrap = document.getElementById('search-wrap');
  if (!wrap) return;
  wrap.classList.toggle('has-value', !!(val && val.length > 0));
}

function _setSearchHeaderTitle(label) {
  const titleEl = document.querySelector('#page-home .home-side-list > .section > .section-header > span:first-child');
  if (titleEl && titleEl.textContent !== label) titleEl.textContent = label;
}

function _syncSegThumbSoon() {
  if (typeof moveSegThumb === 'function') {
    moveSegThumb(document.querySelector('#segmented button.active'));
  }
}

function _clearSearchInlineStyles() {
  const nav = document.querySelector('#page-home .nav');
  const stats = document.querySelector('#page-home .home-side-stats');
  const list = document.querySelector('#page-home .home-side-list');
  [nav, stats, list].forEach(el => {
    if (!el) return;
    el.style.transition = '';
    el.style.transform = '';
    el.style.opacity = '';
  });
}

function enterSearch() {
  if (document.body.classList.contains('search-active')) {
    const inp = document.getElementById('search');
    syncSearchClearUI(inp ? inp.value : '');
    return;
  }
  clearTimeout(_searchAnimTimer);
  _searchWasActive = true;
  _preSearchScrollTop = document.documentElement.scrollTop || document.body.scrollTop || window.scrollY || 0;
  document.body.classList.add('search-active');
  const inp = document.getElementById('search');
  syncSearchClearUI(inp ? inp.value : '');
  _setSearchHeaderTitle('搜索结果');

  if (window.innerWidth > 767) return;

  const nav = document.querySelector('#page-home .nav');
  const stats = document.querySelector('#page-home .home-side-stats');
  const list = document.querySelector('#page-home .home-side-list');
  const sectionHdr = document.querySelector('#page-home .home-side-list > .section > .section-header');

  // Measure distance to bring the section header right under safe-area top
  const safeTop = (nav && parseFloat(getComputedStyle(nav).paddingTop)) || 0;
  const anchorEl = sectionHdr || list;
  const dy = anchorEl ? Math.max(0, anchorEl.getBoundingClientRect().top - (safeTop + 10)) : 0;

  document.body.classList.add('search-animating');
  // Snap start frame with no transition (pure GPU layers)
  [nav, stats, list].forEach(el => {
    if (!el) return;
    el.style.transition = 'none';
    el.style.transform = 'translate3d(0, 0, 0)';
    el.style.opacity = '1';
  });
  if (list) void list.offsetHeight;

  const ease = 'cubic-bezier(0.22, 1, 0.36, 1)';
  requestAnimationFrame(() => {
    if (nav) {
      nav.style.transition = `transform 0.24s ${ease}, opacity 0.16s ease`;
      nav.style.transform = 'translate3d(0, -16px, 0)';
      nav.style.opacity = '0';
    }
    if (stats) {
      stats.style.transition = `transform 0.26s ${ease}, opacity 0.18s ease`;
      stats.style.transform = 'translate3d(0, -22px, 0)';
      stats.style.opacity = '0';
    }
    if (list) {
      list.style.transition = `transform 0.26s ${ease}`;
      list.style.transform = `translate3d(0, -${dy.toFixed(1)}px, 0)`;
    }
  });

  // After GPU animation lands, swap invisibly to settled static layout (zero jump)
  _searchAnimTimer = setTimeout(() => {
    if (!document.body.classList.contains('search-active')) return;
    if (list) list.style.transition = 'none';
    document.body.classList.add('search-settled');
    document.body.classList.remove('search-animating');
    _clearSearchInlineStyles();
    window.scrollTo(0, 0);
    _syncSegThumbSoon();
  }, 270);
}

function exitSearch() {
  clearTimeout(_searchTimer);
  clearTimeout(_searchAnimTimer);
  const inp = document.getElementById('search');
  const hadQuery = !!(searchQ || (inp && inp.value));
  if (inp) {
    inp.value = '';
    inp.blur();
  }
  searchQ = '';
  syncSearchClearUI('');
  _setSearchHeaderTitle('最近记录');
  const restoreY = _preSearchScrollTop || 0;
  _searchWasActive = false;

  if (hadQuery) render(false);

  if (window.innerWidth > 767) {
    document.body.classList.remove('search-active', 'search-settled', 'search-animating');
    _clearSearchInlineStyles();
    return;
  }

  const nav = document.querySelector('#page-home .nav');
  const stats = document.querySelector('#page-home .home-side-stats');
  const list = document.querySelector('#page-home .home-side-list');
  const sectionHdr = document.querySelector('#page-home .home-side-list > .section > .section-header');

  // If already in settled state, prepare FLIP reverse before removing display:none
  const wasSettled = document.body.classList.contains('search-settled');
  const startTop = sectionHdr ? sectionHdr.getBoundingClientRect().top : 0;

  document.body.classList.add('search-animating');
  document.body.classList.remove('search-settled');
  document.body.classList.remove('search-active');

  if (wasSettled) {
    window.scrollTo(0, restoreY);
    const endTop = sectionHdr ? sectionHdr.getBoundingClientRect().top : 0;
    const dy = endTop - startTop;
    [nav, stats, list].forEach(el => {
      if (!el) return;
      el.style.transition = 'none';
    });
    if (nav) {
      nav.style.transform = 'translate3d(0, -16px, 0)';
      nav.style.opacity = '0';
    }
    if (stats) {
      stats.style.transform = 'translate3d(0, -22px, 0)';
      stats.style.opacity = '0';
    }
    if (list) {
      list.style.transform = `translate3d(0, -${dy.toFixed(1)}px, 0)`;
    }
    if (list) void list.offsetHeight;
  }

  const ease = 'cubic-bezier(0.22, 1, 0.36, 1)';
  requestAnimationFrame(() => {
    if (nav) {
      nav.style.transition = `transform 0.28s ${ease}, opacity 0.22s ease`;
      nav.style.transform = 'translate3d(0, 0, 0)';
      nav.style.opacity = '1';
    }
    if (stats) {
      stats.style.transition = `transform 0.28s ${ease}, opacity 0.22s ease`;
      stats.style.transform = 'translate3d(0, 0, 0)';
      stats.style.opacity = '1';
    }
    if (list) {
      list.style.transition = `transform 0.28s ${ease}`;
      list.style.transform = 'translate3d(0, 0, 0)';
    }
  });

  _searchAnimTimer = setTimeout(() => {
    document.body.classList.remove('search-animating');
    _clearSearchInlineStyles();
    _syncSegThumbSoon();
  }, 300);
}

function handleSearchBlur() {
  setTimeout(() => {
    const inp = document.getElementById('search');
    if (document.activeElement === inp) return;
    if (Date.now() < _searchKeepAliveUntil) return;
    if (!searchQ && (!inp || !inp.value.trim()) && document.body.classList.contains('search-active')) {
      exitSearch();
    }
  }, 120);
}

function handleSearchKey(e) {
  if (e.key === 'Enter') {
    e.preventDefault();
    const inp = document.getElementById('search');
    if (inp) inp.blur();
  } else if (e.key === 'Escape') {
    e.preventDefault();
    exitSearch();
  }
}

function onSearch(v) {
  searchQ = (v || '').trim();
  syncSearchClearUI(v || '');
  if (searchQ && !document.body.classList.contains('search-active')) {
    enterSearch();
  }
  clearTimeout(_searchTimer);
  _searchTimer = setTimeout(() => render(false), 120);
}

function clearSearch() {
  const inp = document.getElementById('search');
  if (inp) {
    inp.value = '';
    inp.focus();
  }
  onSearch('');
}

function syncCatSuggActive() {
  var inp = document.getElementById('f-category');
  var val = inp ? inp.value.trim() : '';
  document.querySelectorAll('#cat-sugg span').forEach(function(sp) {
    sp.classList.toggle('active', !!val && sp.getAttribute('data-cat') === val);
  });
}
function pickCat(c) {
  var inp = document.getElementById('f-category');
  if (inp) inp.value = c;
  syncCatSuggActive();
}
function setType(t) {
  currentType = t;
  document.getElementById('btn-expend').classList.toggle('active', t === '支出');
  document.getElementById('btn-income').classList.toggle('active', t === '收入');
}

function setCatFromTop(c) {
  currentCat = c;
  render(true);
  showPage('home');
}


let ocrType = '支出';
function openOcr() {
  var os = document.getElementById('ocr-sheet');
  var om = document.getElementById('ocr-mask');
  setSheetOriginFrom(os, document.getElementById('fab-ocr'));
  requestAnimationFrame(function() {
    document.body.classList.add('sheet-open');
    if (os) os.classList.remove('settled');
    if (om) om.classList.add('show');
    if (os) os.classList.add('show');
    setTimeout(function() {
      var o = document.getElementById('ocr-sheet');
      if (o && o.classList.contains('show')) o.classList.add('settled');
    }, 340);
  });
  setOcrType('支出');
  loadOcrInbox(true);
}
function closeOcr() {
  var os = document.getElementById('ocr-sheet');
  var om = document.getElementById('ocr-mask');
  if (!os) {
    document.body.classList.remove('sheet-open', 'sheet-closing');
    if (om) om.classList.remove('show');
    return;
  }
  os.classList.remove('dragging', 'settled');
  os.style.removeProperty('transform');
  os.style.removeProperty('transition');
  setSheetOriginFrom(os, null);
  document.body.classList.add('sheet-closing');
  if (om) om.classList.remove('show');
  requestAnimationFrame(function() {
    os.classList.remove('show');
  });
  setTimeout(function() {
    document.body.classList.remove('sheet-open', 'sheet-closing');
  }, 340);
}
function setOcrType(t) {
  ocrType = t;
  const ex = document.getElementById('ocr-type-expend');
  const inc = document.getElementById('ocr-type-income');
  if (ex) ex.classList.toggle('active', t === '支出');
  if (inc) inc.classList.toggle('active', t === '收入');
}
async function loadOcrInbox(silent) {
  try {
    const res = await api('/ocr/inbox', { method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}' });
    if (res.ok && res.text) {
      document.getElementById('ocr-text').value = res.text;
      if (!silent) toast('已读取收件箱');
      await runOcrParse();
    } else if (!silent) toast(res.message || '收件箱为空');
  } catch (e) { if (!silent) toast('读取失败'); }
}
async function runOcrParse() {
  const text = document.getElementById('ocr-text').value || '';
  if (!text.trim()) { toast('请先粘贴或读取 OCR 文本'); return; }
  try {
    const res = await api('/ocr/parse', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ text })
    });
    if (!res.ok) { toast(res.message || '解析失败'); return; }
    const p = res.parsed || {};
    if (p.type) setOcrType(p.type);
    document.getElementById('ocr-amount').value = p.amount != null ? p.amount : '';
    document.getElementById('ocr-category').value = p.category || '';
    document.getElementById('ocr-note').value = p.note || '';
    document.getElementById('ocr-currency').value = p.currency || baseCode();
    document.getElementById('ocr-hints').textContent = (p.hints || []).join('；');
    document.getElementById('ocr-confidence').textContent = '置信度 ' + Math.round((p.confidence || 0) * 100) + '%';
    toast(p.amount ? '解析完成' : '请补全金额');
  } catch (e) { toast('网络错误'); }
}
function applyOcrParse() {
  const amount = document.getElementById('ocr-amount').value;
  const category = document.getElementById('ocr-category').value;
  const note = document.getElementById('ocr-note').value;
  const currency = (document.getElementById('ocr-currency').value || baseCode()).toUpperCase();
  closeOcr();
  openAdd();
  setType(ocrType);
  document.getElementById('f-amount').value = amount;
  document.getElementById('f-category').value = category;
  document.getElementById('f-note').value = note;
  txCurrency = currency;
  renderTxCurrencyChips();
  updateFxPreview();
}
async function saveOcrBill() {
  const amount = parseFloat(document.getElementById('ocr-amount').value);
  const category = (document.getElementById('ocr-category').value || '').trim();
  const note = (document.getElementById('ocr-note').value || '').trim();
  const currency = (document.getElementById('ocr-currency').value || baseCode()).toUpperCase();
  if (!amount || amount <= 0) { toast('请填写有效金额'); return; }
  if (!category) { toast('请填写分类'); return; }
  const rate = rateToBase(currency);
  try {
    const res = await api('/add', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ type: ocrType, category, amount, note, currency, rate })
    });
    if (res.ok) {
      try { await api('/ocr/clear_inbox', { method:'POST', headers:{'Content-Type':'application/json'}, body:'{}' }); } catch(e) {}
      closeOcr(); showSuccess(); await load(true); toast('已记一笔');
    } else toast(res.message || '保存失败');
  } catch (e) { toast('网络错误'); }
}

var _sheetFocusT = null;
var _sheetCloseT = null;

var _sheetOrigins = {};
function setSheetOriginFrom(sheetEl, btnEl) {
  if (!sheetEl) return;
  if (document.documentElement.dataset.device === 'ipad') {
    sheetEl.style.transformOrigin = 'center center';
    return;
  }
  if (!btnEl) {
    if (_sheetOrigins[sheetEl.id]) sheetEl.style.transformOrigin = _sheetOrigins[sheetEl.id];
    return;
  }
  var br = btnEl.getBoundingClientRect();
  if (!br.width) return;
  var cx = br.left + br.width / 2;
  var cy = br.top + br.height / 2;
  var ox = Math.max(0, Math.min(window.innerWidth, cx));
  var oy = Math.max(0, Math.min(window.innerHeight, cy));
  var origin = Math.round(ox) + 'px ' + Math.round(oy) + 'px';
  _sheetOrigins[sheetEl.id] = origin;
  sheetEl.style.transformOrigin = origin;
}

function presentBillSheet(_autoFocusAmount) {
  var sheet = document.getElementById('sheet');
  var mask = document.getElementById('mask');
  var body = sheet ? sheet.querySelector('.sheet-body') : null;
  if (body) body.scrollTop = 0;
  clearTimeout(_sheetFocusT);
  clearTimeout(_sheetCloseT);
  if (sheet) {
    sheet.classList.remove('dragging');
    sheet.style.transform = '';
  }
  if (mask) mask.style.opacity = '';
  document.body.classList.remove('sheet-closing');
  // 双 rAF 启动，把 DOM 赋值与 GPU 动画彻底拆开
  setSheetOriginFrom(sheet, document.getElementById('fab-add'));
  if (sheet) sheet.classList.remove('settled');
  requestAnimationFrame(function() {
    document.body.classList.add('sheet-open');
    if (mask) mask.classList.add('show');
    if (sheet) sheet.classList.add('show');
    _sheetCloseT = setTimeout(function() {
      var s = document.getElementById('sheet');
      if (s && s.classList.contains('show')) s.classList.add('settled');
    }, 340);
  });
}

function openAdd() {
  editingId = null;
  document.getElementById('sheet-title').textContent = '记一笔';
  document.getElementById('f-amount').value = '';
  document.getElementById('f-category').value = '';
  document.getElementById('f-note').value = '';
  setType(settings.default_type || '支出');
  txCurrency = (settings.default_tx_currency || baseCode()).toUpperCase() || baseCode();
  renderTxCurrencyChips();
  updateFxPreview();
  syncCatSuggActive();
  presentBillSheet(true);
}

function openEdit(id) {
  const b = bills.find(x => x.id === id);
  if (!b) return;
  editingId = id;
  document.getElementById('sheet-title').textContent = '编辑记录';
  document.getElementById('f-amount').value = b.amount;
  document.getElementById('f-category').value = b.category;
  document.getElementById('f-note').value = b.note || '';
  setType(b.type);
  txCurrency = (b.currency || baseCode()).toUpperCase();
  renderTxCurrencyChips();
  updateFxPreview();
  syncCatSuggActive();
  presentBillSheet(false);
}

function setSheetBusy(busy) {
  const save = document.getElementById('btn-save');
  const cancel = document.getElementById('btn-cancel');
  if (save) {
    save.disabled = !!busy;
    save.textContent = busy ? '保存中…' : '完成';
  }
  if (cancel) cancel.disabled = !!busy;
}

function closeSheet() {
  var _bs = document.getElementById('btn-save'); if (_bs && _bs.disabled) return;
  clearTimeout(_sheetFocusT);
  clearTimeout(_sheetCloseT);
  try { document.activeElement && document.activeElement.blur(); } catch (e) {}
  var sh = document.getElementById('sheet');
  var mk = document.getElementById('mask');
  var fab = document.getElementById('fab-add');
  if (fab) {
    fab.style.transform = '';
    fab.classList.remove('bounce', 'open');
  }
  setSheetBusy(false);
  editingId = null;

  if (!sh) {
    document.body.classList.remove('sheet-open', 'sheet-closing');
    if (mk) mk.classList.remove('show');
    return;
  }

  // Keep body.sheet-open ON while shrinking so hidden Dock/FAB do NOT
  // re-enable backdrop-filter blur behind the sheet mid-animation!
  sh.classList.remove('dragging', 'settled');
  sh.style.removeProperty('transform');
  sh.style.removeProperty('transition');
  if (mk) mk.style.opacity = '';
  setSheetOriginFrom(sh, null); // exact cached open origin
  document.body.classList.add('sheet-closing');

  // Pure CSS class transition (never overridden by !important in WKWebView!),
  // while keeping body.sheet-open ON until finished so background blur stays off.
  requestAnimationFrame(function() {
    if (mk) mk.classList.remove('show');
    sh.classList.remove('show');
  });
  _sheetCloseT = setTimeout(function() {
    document.body.classList.remove('sheet-open', 'sheet-closing');
  }, 340);
}

async function saveBill() {
  const amount = parseFloat(document.getElementById('f-amount').value);
  const category = document.getElementById('f-category').value.trim();
  const note = document.getElementById('f-note').value.trim();
  if (!amount || amount <= 0) {
    toast('请输入有效金额');
    document.getElementById('f-amount').focus();
    return;
  }
  if (!category) {
    toast('请输入分类');
    document.getElementById('f-category').focus();
    return;
  }
  setSheetBusy(true);
  try {
    const path = editingId ? '/update' : '/add';
    const rate = rateToBase(txCurrency);
    const body = { type: currentType, category, amount, note, currency: txCurrency, rate };
    if (editingId) body.id = editingId;
    const res = await api(path, {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body)
    });
    if (res.ok) {
      // 先关表单再刷新，避免界面卡住
      document.body.classList.remove('sheet-open');
      document.getElementById('mask').classList.remove('show');
      document.getElementById('sheet').classList.remove('show');
      const fab = document.getElementById('fab-add');
      if (fab) { fab.style.transform = ''; fab.classList.remove('bounce', 'open'); }
      editingId = null;
      setSheetBusy(false);
      showSuccess();
      await load(true);
    } else {
      toast(res.message || '保存失败');
      setSheetBusy(false);
    }
  } catch (e) {
    toast('网络错误');
    setSheetBusy(false);
  }
}

async function delBill(id, btnEl) {
  if (settings.confirm_delete !== false) {
    const ok = await showAlert('删除记录', '确定删除这条记账记录吗？删除后可在几秒内撤销。', [
      { text: '取消', style: 'cancel', value: false },
      { text: '删除', style: 'destructive', value: true }
    ]);
    if (!ok) return;
  }
  const cell = btnEl ? btnEl.closest('.cell') : document.querySelector('.cell[data-id="' + id + '"]');
  if (cell) cell.classList.add('leaving');
  try {
    const res = await api('/delete', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ id })
    });
    if (res.ok) {
      lastDeleted = res.bill || null;
      setTimeout(async () => {
        await load(true);
        if (lastDeleted) {
          const snapshot = lastDeleted;
          toast('已删除', '撤销', async () => {
            try {
              const r = await api('/restore', {
                method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({ bill: snapshot })
              });
              if (r.ok) {
                if (lastDeleted === snapshot) lastDeleted = null;
                toast('已撤销');
                await load(true);
              } else {
                toast(r.message || '撤销失败');
              }
            } catch (e) { toast('网络错误'); }
          });
        } else toast('已删除');
      }, 260);
    } else {
      if (cell) cell.classList.remove('leaving');
      toast(res.message || '删除失败');
    }
  } catch (e) {
    if (cell) cell.classList.remove('leaving');
    toast('网络错误');
  }
}

async function doImport() {
  const ok = await showAlert('导入 CSV', '将从同目录 export_bill.csv 导入记录（不会清空现有数据）。', [
    { text: '取消', style: 'cancel', value: false },
    { text: '导入', style: 'default', value: true }
  ]);
  if (!ok) return;
  try {
    const res = await api('/import', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}' });
    if (res.ok) { toast('已导入 ' + (res.imported || 0) + ' 条'); await load(true); }
    else toast(res.message || '导入失败');
  } catch (e) { toast('网络错误'); }
}

async function repeatLast() {
  if (!bills.length) { toast('暂无记录可重复'); return; }
  const b = bills[0];
  editingId = null;
  document.getElementById('sheet-title').textContent = '重复上一笔';
  document.getElementById('f-amount').value = b.amount;
  document.getElementById('f-category').value = b.category;
  document.getElementById('f-note').value = b.note || '';
  setType(b.type);
  txCurrency = (b.currency || baseCode()).toUpperCase();
  renderTxCurrencyChips();
  updateFxPreview();
  syncCatSuggActive();
  presentBillSheet(false);
}

async function doExport() {
  try {
    const res = await api('/export', { method: 'POST' });
    if (res.ok) toast('已导出到 ' + (res.file || 'export_bill.csv'));
    else toast(res.message || '导出失败');
  } catch (e) { toast('网络错误'); }
}

function updateLargeSub() {
  const el = document.getElementById('large-sub');
  if (!el) return;
  const now = new Date();
  const wk = ['日','一','二','三','四','五','六'][now.getDay()];
  el.textContent = (now.getMonth() + 1) + '月' + now.getDate() + '日 周' + wk + ' · 点右下角 ＋ 记一笔';
}

// 滚动标题：rAF 节流，减少 sticky+blur 合成压力
var _scrollTick = false;
function onPageScroll(sc, nav, title) {
  if (_scrollTick) return;
  _scrollTick = true;
  requestAnimationFrame(function() {
    _scrollTick = false;
    var y = (sc && sc.scrollTop) || window.scrollY || 0;
    if (nav) nav.classList.toggle('scrolled', y > 8);
    if (title) title.classList.toggle('show', y > 48);
  });
}
document.querySelectorAll('.page .scroll').forEach(function(sc) {
  sc.addEventListener('scroll', function() {
    var page = sc.closest('.page');
    if (!page) return;
    onPageScroll(sc, page.querySelector('.nav'), page.querySelector('.nav-title'));
  }, { passive: true });
});

updateLargeSub();
(function(){
  var activeSeg = document.querySelector('#segmented button.active');
  if (activeSeg) {
    var thumb = document.getElementById('seg-thumb');
    if (thumb) {
      thumb.style.width = activeSeg.getBoundingClientRect().width + 'px';
      var x = activeSeg.offsetLeft - 3;
      thumb.style.webkitTransform = 'translate3d(' + x + 'px,0,0) scaleX(1)';
      thumb.style.transform = 'translate3d(' + x + 'px,0,0) scaleX(1)';
    }
  }
})();
window.addEventListener('resize', function() {
  var activeSeg = document.querySelector('#segmented button.active');
  if (activeSeg) moveSegThumb(activeSeg);
});

document.addEventListener('keydown', function(e) {
  if (e.key !== 'Enter') return;
  var sheet = document.getElementById('sheet');
  if (!sheet || !sheet.classList.contains('show')) return;
  var tag = (e.target && e.target.tagName) || '';
  if (tag === 'TEXTAREA') return;
  e.preventDefault();
  saveBill();
});

load(true);
// 仅在前台、无弹层时轮询（保留动画，减少无效重绘）
setInterval(function() {
  if (document.hidden) return;
  var sh = document.getElementById('sheet');
  var ocr = document.getElementById('ocr-sheet');
  if (sh && sh.classList.contains('show')) return;
  if (ocr && ocr.classList.contains('show')) return;
  load(false);
}, 20000);
</script>

<style>
#ysb-native-exit {
  position: fixed; z-index: 150;
  top: calc(env(safe-area-inset-top, 0px) + 18px);
  right: 18px;
  width: 34px; height: 34px;
  padding: 0; margin: 0; line-height: 0;
  border: 0.5px solid var(--lg-edge);
  border-radius: 50%; background: var(--card); color: var(--label);
  display: flex; align-items: center; justify-content: center;
  box-shadow: 0 2px 10px rgba(0,0,0,.10); opacity: .88;
  -webkit-appearance: none; appearance: none;
  transition: opacity 0.2s ease, transform 0.2s ease;
}
#ysb-native-exit svg {
  display: block; width: 14px; height: 14px;
  stroke: currentColor; stroke-width: 2.1; stroke-linecap: round;
  pointer-events: none;
}
#ysb-native-exit:active { transform: scale(.92); opacity: 1; }
</style>
<button id="ysb-native-exit" type="button" aria-label="返回 a-Shell" title="返回 a-Shell"><svg viewBox="0 0 14 14" aria-hidden="true"><path d="M2.5 2.5L11.5 11.5M11.5 2.5L2.5 11.5"/></svg></button>
<script>
(function () {
  var b = document.getElementById('ysb-native-exit');
  if (!b) return;
  b.addEventListener('click', function () {
    b.disabled = true; b.textContent = '…';
    fetch('api/close', {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'})
      .catch(function () { b.disabled = false; b.innerHTML = '<svg viewBox="0 0 14 14" aria-hidden="true"><path d="M2.5 2.5L11.5 11.5M11.5 2.5L2.5 11.5"/></svg>'; });
  });
})();
</script>

<div id="swipe-back-pill" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M15 18l-6-6 6-6"/></svg></div>
</body>
</html>
'''


PAGE_HTML_BYTES = PAGE_HTML.encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body=b"", content_type="text/plain"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            # a-Shell WKWebView 下短连接更稳，避免半开连接卡住
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj):
        # separators 压缩体积，加快 a-Shell WKWebView 解析
        self._send(
            200,
            json.dumps(obj, ensure_ascii=False, separators=(",", ":")),
            "application/json; charset=utf-8",
        )

    def _check_key(self):
        path = self.path.split("?")[0]
        parts = path.strip("/").split("/")
        if not parts or parts[0] != SECRET_KEY:
            self._send(404)
            return None
        return "/" + "/".join(parts[1:]) if len(parts) > 1 else "/"

    def do_GET(self):
        rest = self._check_key()
        if rest is None:
            return
        if rest == "/api/close":
            self._json({"ok": True, "closing": True})
            _close_native_and_server()
            return
        if rest == "/api/chrome/hide":
            ok = chrome_hide_nav()
            return self._json({"ok": ok, "mode": _chrome_mode})
        if rest == "/api/chrome/mode":
            return self._json({"ok": True, "mode": _chrome_mode})
        if rest in ("/", "/index.html"):
            self._send(200, PAGE_HTML_BYTES, "text/html; charset=utf-8")
            return
        if rest == "/api/state":
            # 单连接 + 无网汇率，降低首屏与轮询延迟
            self._json(build_app_state())
            return
        if rest == "/api/rates":
            force = "force=1" in (self.path.split("?")[1] if "?" in self.path else "")
            rates = get_rates(force=force, allow_network=True)
            return self._json({"ok": True, "rates": rates, "currency_meta": CURRENCY_META})
        if rest == "/api/settings":
            s = load_settings()
            s["_version"] = APP_VERSION
            self._json({"ok": True, "settings": s})
            return
        self._send(404)

    def do_POST(self):
        rest = self._check_key()
        if rest is None:
            return
        if rest == "/api/close":
            self._json({"ok": True, "closing": True})
            _close_native_and_server()
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            data = {}

        if rest == "/api/add":
            try:
                t = data.get("type", "").strip()
                cat = data.get("category", "").strip()
                amount = float(data.get("amount", 0))
                note = data.get("note", "").strip()
                settings = load_settings()
                base = (settings.get("base_currency") or "CNY").upper()
                currency = (data.get("currency") or base).upper()
                rate = data.get("rate")
                if rate is None:
                    rates = get_rates(force=False)
                    rate = rate_to_base(currency, base, rates.get("rates") or {})
                else:
                    rate = float(rate) or 1.0
                if t not in ("收入", "支出"):
                    return self._json({"ok": False, "message": "类型无效"})
                if not cat:
                    return self._json({"ok": False, "message": "分类不能为空"})
                if amount <= 0:
                    return self._json({"ok": False, "message": "金额必须大于0"})
                bill_id = add_bill(t, cat, amount, note, currency, rate)
                return self._json({
                    "ok": True, "id": bill_id,
                    "amount_base": base_amount(amount, rate), "rate": rate, "currency": currency
                })
            except Exception as e:
                return self._json({"ok": False, "message": str(e)})

        if rest == "/api/update":
            try:
                bill_id = int(data.get("id", 0))
                t = data.get("type", "").strip()
                cat = data.get("category", "").strip()
                amount = float(data.get("amount", 0))
                note = data.get("note", "").strip()
                settings = load_settings()
                base = (settings.get("base_currency") or "CNY").upper()
                currency = (data.get("currency") or base).upper()
                rate = data.get("rate")
                if rate is None:
                    rates = get_rates(force=False)
                    rate = rate_to_base(currency, base, rates.get("rates") or {})
                else:
                    rate = float(rate) or 1.0
                if t not in ("收入", "支出"):
                    return self._json({"ok": False, "message": "类型无效"})
                if not cat:
                    return self._json({"ok": False, "message": "分类不能为空"})
                if amount <= 0:
                    return self._json({"ok": False, "message": "金额必须大于0"})
                ok = update_bill(bill_id, t, cat, amount, note, currency, rate)
                return self._json({
                    "ok": ok, "message": "" if ok else "记录不存在",
                    "amount_base": base_amount(amount, rate), "rate": rate
                })
            except Exception as e:
                return self._json({"ok": False, "message": str(e)})

        if rest == "/api/delete":
            try:
                bill_id = int(data.get("id", 0))
                ok, bill = delete_bill(bill_id)
                return self._json({
                    "ok": ok,
                    "message": "" if ok else "记录不存在",
                    "bill": bill
                })
            except Exception as e:
                return self._json({"ok": False, "message": str(e)})

        if rest == "/api/restore":
            try:
                bill = data.get("bill") or {}
                if not bill.get("type") or not bill.get("category"):
                    return self._json({"ok": False, "message": "数据无效"})
                new_id = restore_bill(bill)
                return self._json({"ok": True, "id": new_id})
            except Exception as e:
                return self._json({"ok": False, "message": str(e)})

        if rest == "/api/export":
            try:
                rows = get_all_bills()
                if not rows:
                    return self._json({"ok": False, "message": "暂无记录"})
                with open(CSV_FILE, "w", encoding="utf-8-sig", newline="") as f:
                    writer = csv.writer(f)
                    writer.writerow(["收支类型", "分类", "金额", "币种", "汇率", "本位金额", "备注", "时间"])
                    for r in reversed(rows):
                        writer.writerow([r["type"], r["category"], r["amount"], r.get("currency",""), r.get("rate",1), r.get("amount_base", r["amount"]), r["note"], r["created_at"]])
                return self._json({"ok": True, "file": os.path.basename(CSV_FILE)})
            except Exception as e:
                return self._json({"ok": False, "message": str(e)})

        if rest == "/api/import":
            try:
                # 优先读请求体 rows；否则尝试读取本地 export_bill.csv
                rows = data.get("rows")
                if not rows:
                    if not os.path.exists(CSV_FILE):
                        return self._json({"ok": False, "message": "未找到 export_bill.csv"})
                    rows = []
                    with open(CSV_FILE, "r", encoding="utf-8-sig") as f:
                        reader = csv.DictReader(f)
                        for row in reader:
                            rows.append({
                                "type": row.get("收支类型") or row.get("type") or "",
                                "category": row.get("分类") or row.get("category") or "",
                                "amount": row.get("金额") or row.get("amount") or 0,
                                "currency": row.get("币种") or row.get("currency") or "",
                                "rate": row.get("汇率") or row.get("rate") or 1,
                                "note": row.get("备注") or row.get("note") or "",
                                "created_at": row.get("时间") or row.get("created_at") or "",
                            })
                n = import_csv_rows(rows)
                return self._json({"ok": True, "imported": n})
            except Exception as e:
                return self._json({"ok": False, "message": str(e)})

        if rest == "/api/rates":
            # POST 强制刷新汇率
            rates = get_rates(force=True)
            return self._json({"ok": True, "rates": rates, "currency_meta": CURRENCY_META})

        if rest == "/api/settings":
            try:
                current = load_settings()
                for k, v in data.items():
                    if k in DEFAULT_SETTINGS:
                        current[k] = v
                # 切换本位币时清空 default_tx 若未指定
                saved = save_settings(current)
                saved["_version"] = APP_VERSION
                # 本位币变更时强制刷新汇率
                if "base_currency" in data:
                    get_rates(force=True)
                return self._json({"ok": True, "settings": saved, "rates": get_rates(force=False)})
            except Exception as e:
                return self._json({"ok": False, "message": str(e)})


        if rest == "/api/ocr/parse":
            try:
                text = data.get("text")
                if text is None:
                    text = read_ocr_inbox()
                parsed = parse_ocr_text(text, get_categories())
                return self._json({"ok": True, "parsed": parsed, "from_inbox": not bool(data.get("text"))})
            except Exception as e:
                return self._json({"ok": False, "message": str(e)})

        if rest == "/api/ocr/inbox":
            try:
                text = read_ocr_inbox()
                return self._json({"ok": True, "text": text, "path": os.path.basename(OCR_INBOX_FILE)})
            except Exception as e:
                return self._json({"ok": False, "message": str(e)})

        if rest == "/api/ocr/clear_inbox":
            try:
                clear_ocr_inbox()
                return self._json({"ok": True})
            except Exception as e:
                return self._json({"ok": False, "message": str(e)})

        if rest == "/api/clear":
            try:
                n = clear_all_bills()
                return self._json({"ok": True, "deleted": n})
            except Exception as e:
                return self._json({"ok": False, "message": str(e)})

        self._send(404)


def is_ashell():
    return os.environ.get("TERM_PROGRAM") == "a-Shell"




# ---------------------------------------------------------------------------
# a-Shell 浏览器启动（稳定优先，避免 ObjC 强改导致闪退）
#
# BariStore 的全屏自有 WKWebView 依赖完整主线程 ObjC 桥与生命周期管理；
# 轻量实现易在 a-Shell 内闪退。此处默认仅用官方 internalbrowser。
# 可选环境变量：
#   YSBILLS_HIDE_NAV=1   尝试隐藏 a-Shell 导航栏（实验，仍可能不稳定）
# ---------------------------------------------------------------------------
_chrome_mode = "none"  # ashell | none
_chrome_lock = threading.Lock()
_hide_nav_enabled = os.environ.get("YSBILLS_HIDE_NAV", "").strip() in ("1", "true", "yes", "on")


def _hide_ashell_nav_bars():
    """实验性：隐藏 a-Shell internalbrowser 导航栏。默认关闭。"""
    global _chrome_mode
    if not _hide_nav_enabled:
        return False
    try:
        import ctypes
        # 仅在主路径失败时调用，全部包在 try 中，任何错误直接放弃
        objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        # arm64 必须带正确原型的 msgSend；出错即退出，不碰 UI
        msg = objc.objc_msgSend
        msg.restype = ctypes.c_void_p
        msg.argtypes = [ctypes.c_void_p, ctypes.c_void_p]

        def sel(n):
            return objc.sel_registerName(n.encode())

        def cls(n):
            return objc.objc_getClass(n.encode())

        app = msg(cls("UIApplication"), sel("sharedApplication"))
        if not app:
            return False
        # 不遍历复杂视图树（易崩），直接放弃深度操作
        return False
    except Exception:
        return False



# ---------------------------------------------------------------------------
# BariStore-style native full-screen presenter.
#
# This is deliberately isolated: if the iOS runtime or a required UIKit/WebKit
# API is unavailable, launch falls back to a-Shell's internalbrowser.
# All UIKit/WebKit work is dispatched synchronously to the main queue.
# ---------------------------------------------------------------------------
class _NativeWKBridge:
    _ID = __import__("ctypes").c_void_p
    _BOOL = __import__("ctypes").c_bool
    _LONG = __import__("ctypes").c_long
    _ULONG = __import__("ctypes").c_ulong

    def __init__(self):
        import ctypes
        self.ctypes = ctypes
        self.objc = None
        self.libc = None
        self.dispatch = None
        self.main_queue = None
        self.callbacks = []
        self.prototypes = {}
        self.vc = None
        self.wv = None
        self.window_id = None
        self.lock = threading.RLock()
        self.available = False
        try:
            self.objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
            for framework in (
                "/System/Library/Frameworks/Foundation.framework/Foundation",
                "/System/Library/Frameworks/UIKit.framework/UIKit",
                "/System/Library/Frameworks/WebKit.framework/WebKit",
            ):
                ctypes.CDLL(framework)
            self.objc.objc_getClass.restype = self._ID
            self.objc.objc_getClass.argtypes = [ctypes.c_char_p]
            self.objc.sel_registerName.restype = self._ID
            self.objc.sel_registerName.argtypes = [ctypes.c_char_p]
            self.send_at = ctypes.cast(self.objc.objc_msgSend, ctypes.c_void_p).value
            self.libc = ctypes.CDLL(None)
            queue_addr = ctypes.addressof(ctypes.c_char.in_dll(self.libc, "_dispatch_main_q"))
            self.main_queue = ctypes.c_void_p(queue_addr)
            self.dispatch = self.libc.dispatch_sync_f
            self.dispatch.restype = None
            self._TURN = ctypes.CFUNCTYPE(None, ctypes.c_void_p)
            self.dispatch.argtypes = [ctypes.c_void_p, ctypes.c_void_p, self._TURN]
            self.available = True
        except Exception as e:
            self.error = str(e)

    def _class(self, name):
        value = self.objc.objc_getClass(name.encode("utf-8"))
        if not value:
            raise RuntimeError("UIKit class unavailable: " + name)
        return value

    def _sel(self, name):
        return self.objc.sel_registerName(name.encode("utf-8"))

    def _msg(self, obj, name, *args, restype=None, argtypes=()):
        if not obj:
            raise RuntimeError("nil receiver for " + name)
        if restype is None:
            restype = self._ID
        key = (restype, tuple(argtypes))
        fn = self.prototypes.get(key)
        if fn is None:
            fn = self.prototypes[key] = self.ctypes.CFUNCTYPE(
                restype, self._ID, self._ID, *argtypes
            )(self.send_at)
        return fn(obj, self._sel(name), *args)

    def _items(self, collection):
        if not collection:
            return []
        if self._msg(collection, "respondsToSelector:", self._sel("allObjects"),
                      restype=self._BOOL, argtypes=[self._ID]):
            collection = self._msg(collection, "allObjects")
        count = self._msg(collection, "count", restype=self._ULONG)
        return [
            self._msg(collection, "objectAtIndex:", i,
                      argtypes=[self._ULONG])
            for i in range(count)
        ]

    def _text(self, obj):
        if not obj:
            return ""
        raw = self._msg(obj, "UTF8String", restype=self.ctypes.c_char_p)
        return raw.decode("utf-8", "replace") if raw else ""

    def _main(self, function, timeout=4.0):
        if not self.available:
            raise RuntimeError(getattr(self, "error", "iOS bridge unavailable"))
        result = {}
        done = threading.Event()

        def work(_context):
            pool = None
            try:
                pool = self._msg(self._msg(self._class("NSAutoreleasePool"), "alloc"), "init")
                result["value"] = function()
            except BaseException as exc:
                result["error"] = exc
            finally:
                if pool:
                    try:
                        self._msg(pool, "drain", restype=None)
                    except Exception:
                        pass
                done.set()

        callback = self._TURN(work)
        self.callbacks.append(callback)  # callback must outlive dispatch
        self.dispatch(self.main_queue, None, callback)
        if not done.wait(timeout):
            raise TimeoutError("iOS main thread did not respond")
        if "error" in result:
            raise result["error"]
        return result.get("value")

    def present(self, url, theme="system"):
        with self.lock:
            if self.vc:
                return True

            def make():
                app = self._msg(self._class("UIApplication"), "sharedApplication")
                scenes = self._items(self._msg(app, "connectedScenes"))
                if not scenes:
                    raise RuntimeError("No active iOS window scene")

                # Prefer the foreground-active scene.
                scene = None
                for candidate in scenes:
                    state = self._msg(candidate, "activationState", restype=self._LONG)
                    if state == 0:
                        scene = candidate
                        break
                if scene is None and len(scenes) == 1:
                    scene = scenes[0]
                if scene is None:
                    raise RuntimeError("Could not identify the active iOS window")

                delegate = self._msg(scene, "delegate")
                window = self._msg(delegate, "window") if delegate else None
                if not window:
                    raise RuntimeError("a-Shell window unavailable")
                root = self._msg(window, "rootViewController")
                if not root or self._msg(root, "presentedViewController"):
                    raise RuntimeError("Another view controller is already presented")

                wv = vc = None
                try:
                    wv = self._msg(self._msg(self._class("WKWebView"), "alloc"), "init")
                    vc = self._msg(self._msg(self._class("UIViewController"), "alloc"), "init")
                    if not wv or not vc:
                        raise RuntimeError("Could not create WKWebView")
                    self._msg(window, "endEditing:", True, restype=self._BOOL,
                              argtypes=[self._BOOL])
                    self._msg(wv, "setTranslatesAutoresizingMaskIntoConstraints:",
                              False, restype=None, argtypes=[self._BOOL])
                    self._msg(wv, "setOpaque:", False, restype=None,
                              argtypes=[self._BOOL])
                    if self._msg(wv, "respondsToSelector:",
                                 self._sel("setAllowsBackForwardNavigationGestures:"),
                                 restype=self._BOOL, argtypes=[self._ID]):
                        self._msg(wv, "setAllowsBackForwardNavigationGestures:", False,
                                  restype=None, argtypes=[self._BOOL])
                    self._msg(wv, "setBackgroundColor:",
                              self._msg(self._class("UIColor"), "clearColor"),
                              restype=None, argtypes=[self._ID])

                    view = self._msg(vc, "view")
                    self._msg(view, "setBackgroundColor:",
                              self._msg(self._class("UIColor"), "systemGroupedBackgroundColor"),
                              restype=None, argtypes=[self._ID])
                    self._msg(view, "addSubview:", wv, restype=None, argtypes=[self._ID])

                    if not self._msg(view, "respondsToSelector:",
                                     self._sel("keyboardLayoutGuide"),
                                     restype=self._BOOL, argtypes=[self._ID]):
                        raise RuntimeError("iOS keyboardLayoutGuide is unavailable")
                    guide = self._msg(view, "keyboardLayoutGuide")
                    if self._msg(guide, "respondsToSelector:",
                                 self._sel("setUsesBottomSafeArea:"),
                                 restype=self._BOOL, argtypes=[self._ID]):
                        self._msg(guide, "setUsesBottomSafeArea:", False,
                                  restype=None, argtypes=[self._BOOL])

                    anchors = (
                        ("topAnchor", self._msg(view, "topAnchor")),
                        ("leadingAnchor", self._msg(view, "leadingAnchor")),
                        ("trailingAnchor", self._msg(view, "trailingAnchor")),
                        ("bottomAnchor", self._msg(guide, "topAnchor")),
                    )
                    for edge, anchor in anchors:
                        constraint = self._msg(
                            self._msg(wv, edge), "constraintEqualToAnchor:",
                            anchor, argtypes=[self._ID]
                        )
                        self._msg(constraint, "setActive:", True, restype=None,
                                  argtypes=[self._BOOL])

                    request_url = self._msg(
                        self._class("NSURL"), "URLWithString:",
                        self._msg(self._class("NSString"), "stringWithUTF8String:",
                                  url.encode("utf-8"), restype=self._ID,
                                  argtypes=[self.ctypes.c_char_p]),
                        argtypes=[self._ID]
                    )
                    request = self._msg(
                        self._class("NSURLRequest"), "requestWithURL:",
                        request_url, argtypes=[self._ID]
                    )
                    self._msg(wv, "loadRequest:", request, restype=None,
                              argtypes=[self._ID])

                    styles = {"system": 0, "light": 1, "dark": 2}
                    self._msg(vc, "setOverrideUserInterfaceStyle:",
                              styles.get(theme, 0), restype=None,
                              argtypes=[self._LONG])
                    self._msg(vc, "setModalPresentationStyle:", 0,
                              restype=None, argtypes=[self._LONG])  # full screen
                    self._msg(vc, "setModalTransitionStyle:", 2,
                              restype=None, argtypes=[self._LONG])  # cross dissolve
                    self._msg(root, "presentViewController:animated:completion:",
                              vc, True, None, restype=None,
                              argtypes=[self._ID, self._BOOL, self._ID])
                    session = self._msg(scene, "session")
                    self.window_id = self._text(
                        self._msg(session, "persistentIdentifier")
                    )
                    return vc, wv
                except BaseException:
                    for obj in (wv, vc):
                        if obj:
                            try:
                                self._msg(obj, "release", restype=None)
                            except Exception:
                                pass
                    raise

            self.vc, self.wv = self._main(make)
            return True

    def close(self):
        with self.lock:
            if not self.vc:
                return False
            vc, wv = self.vc, self.wv
            self.vc = self.wv = None

            def dismiss():
                center = self._msg(self._class("NSNotificationCenter"), "defaultCenter")
                name = self._msg(
                    self._class("NSString"), "stringWithUTF8String:",
                    b"hideWebView", restype=self._ID,
                    argtypes=[self.ctypes.c_char_p]
                )
                self._msg(center, "postNotificationName:object:", name, None,
                          restype=None, argtypes=[self._ID, self._ID])
                self._msg(vc, "dismissViewControllerAnimated:completion:",
                          True, None, restype=None,
                          argtypes=[self._BOOL, self._ID])
                for obj in (wv, vc):
                    if obj:
                        self._msg(obj, "release", restype=None)

            try:
                self._main(dismiss)
                return True
            except Exception:
                # Keep a-Shell usable even if dismissal fails.
                self.vc, self.wv = vc, wv
                raise


_NATIVE_BRIDGE = _NativeWKBridge()


def _close_native_and_server():
    """Dismiss the native view, then let run_gui() return to the terminal."""
    global _gui_server
    try:
        if _NATIVE_BRIDGE.vc:
            _NATIVE_BRIDGE.close()
    finally:
        server = _gui_server
        if server:
            threading.Thread(target=server.shutdown, daemon=True).start()


_gui_server = None



def open_chrome(url):
    """Open a BariStore-style full-screen WKWebView; fall back safely."""
    global _chrome_mode
    with _chrome_lock:
        if is_ashell():
            try:
                theme = load_settings().get("theme", "system")
                if _NATIVE_BRIDGE.present(url, theme):
                    _chrome_mode = "native"
                    print("界面：独立 UIKit / WKWebView 全屏模式")
                    return True
            except Exception as e:
                print("原生全屏窗口不可用，回退 internalbrowser：", e)
            try:
                import subprocess
                subprocess.Popen(["internalbrowser", url])
                _chrome_mode = "ashell"
                print("界面：a-Shell internalbrowser（回退模式）")
                return True
            except Exception as e:
                print("打开 internalbrowser 失败:", e)
        try:
            webbrowser.open(url)
            _chrome_mode = "none"
            return True
        except Exception:
            return False


def chrome_hide_nav():
    """页面 resize 回调；默认空操作，避免闪退。"""
    if not _hide_nav_enabled:
        return False
    try:
        return _hide_ashell_nav_bars()
    except Exception:
        return False


def open_browser(url):
    return open_chrome(url)


def cmd_help():
    print("""YSBills — a-Shell 个人记账

用法:
  ysbills                 打开图形界面
  ysbills gui             同上
  ysbills add <金额> [选项]  命令行快速记账
  ysbills list [n]        最近 n 条（默认 10）
  ysbills stats           汇总统计
  ysbills ocr [文件]      解析 OCR 文本并预览（默认 ocr_inbox.txt）
  ysbills ocr-save [文件] 解析并直接入账
  ysbills export          导出 CSV
  ysbills rates           刷新并显示汇率
  ysbills help            帮助

add 选项:
  -t 支出|收入     类型（默认支出）
  -c 分类         分类（默认「其他」）
  -n 备注
  -u CNY|USD|…   币种（默认本位币）

示例:
  ysbills add 28.5 -c 餐饮 -n 美团
  ysbills add 12 -u USD -c 购物
  ysbills list 20
  ysbills ocr-save

（未安装命令时可用: python bills_gui.py <子命令>）
""")


def cmd_add(argv):
    import argparse
    p = argparse.ArgumentParser(prog="ysbills add", add_help=False)
    p.add_argument("amount", type=float)
    p.add_argument("-t", "--type", default="支出", choices=["支出", "收入"])
    p.add_argument("-c", "--category", default="其他")
    p.add_argument("-n", "--note", default="")
    p.add_argument("-u", "--currency", default="")
    args, _ = p.parse_known_args(argv)
    settings = load_settings()
    base = (settings.get("base_currency") or "CNY").upper()
    currency = (args.currency or base).upper()
    rates = get_rates(force=False)
    rate = rate_to_base(currency, base, rates.get("rates") or {})
    bill_id = add_bill(args.type, args.category, args.amount, args.note, currency, rate)
    base_amt = base_amount(args.amount, rate)
    print(f"已记账 #{bill_id}  {args.type}  {args.category}  {currency} {args.amount:.2f}  ≈{base} {base_amt:.2f}")


def cmd_list(argv):
    n = 10
    if argv:
        try:
            n = max(1, int(argv[0]))
        except Exception:
            pass
    rows = get_all_bills()[:n]
    if not rows:
        print("暂无记录")
        return
    for r in rows:
        flag = "+" if r["type"] == "收入" else "-"
        extra = ""
        if r.get("currency") and r.get("amount_base") is not None:
            extra = f"  [{r['currency']} {r['amount']:.2f}]"
        print(f"#{r['id']:<4} {r['created_at'][:16]:<16} {r['type']:<4} {r['category']:<8} {flag}{r.get('amount_base', r['amount']):.2f}{extra}  {r['note']}")


def cmd_stats(_argv=None):
    st = get_stats()
    settings = load_settings()
    base = settings.get("base_currency") or "CNY"
    print(f"本位币: {base}")
    print(f"结余:   {st['balance']:.2f}")
    print(f"总收入: {st['income']:.2f}")
    print(f"总支出: {st['expend']:.2f}")
    print(f"本月支出: {st['month_expend']:.2f}  本周支出: {st['week_expend']:.2f}")
    print(f"今日支出: {st['today_expend']:.2f}  日均: {st['daily_avg']:.2f}")
    print(f"共 {st['count']} 笔")


def cmd_ocr(argv, save=False):
    path = argv[0] if argv else OCR_INBOX_FILE
    if path == "inbox" or path == "-":
        text = read_ocr_inbox()
    elif os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    else:
        text = read_ocr_inbox()
        if not text:
            print(f"未找到文本：{path}")
            return
    parsed = parse_ocr_text(text, get_categories())
    print("解析结果:")
    print(f"  类型: {parsed['type']}")
    print(f"  金额: {parsed['amount']}")
    print(f"  分类: {parsed['category']}")
    print(f"  币种: {parsed['currency'] or '(本位币)'}")
    print(f"  备注: {parsed['note']}")
    print(f"  置信度: {parsed['confidence']:.0%}")
    if parsed.get("hints"):
        print("  提示:", "；".join(parsed["hints"]))
    if not save:
        return
    if not parsed.get("amount"):
        print("金额无效，未入账")
        return
    settings = load_settings()
    base = (settings.get("base_currency") or "CNY").upper()
    currency = (parsed.get("currency") or base).upper()
    rates = get_rates(force=False)
    rate = rate_to_base(currency, base, rates.get("rates") or {})
    bill_id = add_bill(
        parsed["type"], parsed["category"], float(parsed["amount"]),
        parsed.get("note") or "", currency, rate
    )
    clear_ocr_inbox()
    print(f"已入账 #{bill_id}")


def cmd_export(_argv=None):
    rows = get_all_bills()
    if not rows:
        print("暂无记录")
        return
    with open(CSV_FILE, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["收支类型", "分类", "金额", "币种", "汇率", "本位金额", "备注", "时间"])
        for r in reversed(rows):
            writer.writerow([
                r["type"], r["category"], r["amount"], r.get("currency", ""),
                r.get("rate", 1), r.get("amount_base", r["amount"]),
                r["note"], r["created_at"]
            ])
    print(f"已导出 {len(rows)} 条 → {CSV_FILE}")


def cmd_rates(_argv=None):
    r = get_rates(force=True)
    print(f"本位: {r.get('base')}  来源: {r.get('source')}  日期: {r.get('date')}")
    rates = r.get("rates") or {}
    for code in ["USD", "EUR", "GBP", "JPY", "HKD", "CNY"]:
        if code in rates and code != r.get("base"):
            to_base = rate_to_base(code, r.get("base"), rates)
            print(f"  1 {code} = {to_base:.4f} {r.get('base')}")


def run_gui():
    global _gui_server
    print(f"数据文件：{DB_FILE}")
    print(f"设置文件：{SETTINGS_FILE}")
    print("正在启动图形界面…")
    # 加快端口复用，减少 TIME_WAIT 导致的二次启动失败
    try:
        ThreadingHTTPServer.allow_reuse_address = True
    except Exception:
        pass
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    _gui_server = server
    server.daemon_threads = True
    url = f"http://127.0.0.1:{PORT}/{SECRET_KEY}/"
    print(f"地址：{url}")
    print("提示：在 a-Shell 中按 Ctrl+C 可退出\n")

    def open_later():
        import time
        time.sleep(0.05)  # 仅等待监听就绪
        open_browser(url)

    def warm_rates():
        try:
            get_rates(force=False, allow_network=True)
        except Exception:
            pass

    threading.Thread(target=open_later, daemon=True).start()
    # 后台预热汇率，不挡首屏
    threading.Thread(target=warm_rates, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
        try:
            if _NATIVE_BRIDGE.vc:
                _NATIVE_BRIDGE.close()
        except Exception:
            pass
        server.shutdown()
    finally:
        _gui_server = None


def main(argv=None):
    argv = list(argv if argv is not None else sys.argv[1:])
    init_db()
    if not os.path.exists(SETTINGS_FILE):
        save_settings(DEFAULT_SETTINGS)
    else:
        load_settings()

    if not argv or argv[0] in ("gui", "ui", "open"):
        return run_gui()

    cmd = argv[0]
    rest = argv[1:]
    if cmd in ("help", "-h", "--help"):
        return cmd_help()
    if cmd == "add":
        return cmd_add(rest)
    if cmd == "list":
        return cmd_list(rest)
    if cmd == "stats":
        return cmd_stats(rest)
    if cmd == "ocr":
        return cmd_ocr(rest, save=False)
    if cmd in ("ocr-save", "ocr_save"):
        return cmd_ocr(rest, save=True)
    if cmd == "export":
        return cmd_export(rest)
    if cmd == "rates":
        return cmd_rates(rest)
    print(f"未知命令: {cmd}\n")
    cmd_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main() or 0)