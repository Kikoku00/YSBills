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
APP_VERSION = "1.6.0"

DEFAULT_SETTINGS = {
    "theme": "system",          # system | light | dark
    "accent": "blue",           # 强调色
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
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="default">
<title>YSBills</title>
<style>
:root {
  --bg: #f2f2f7; --card: #ffffff; --label: #000000;
  --label2: rgba(60,60,67,0.6); --label3: rgba(60,60,67,0.3);
  --sep: rgba(60,60,67,0.29); --fill: rgba(120,120,128,0.2);
  --blue: #007aff; --green: #34c759; --red: #ff3b30; --orange: #ff9500;
  --accent: #007aff; --accent-light: #64d2ff; --accent-dark: #0a84ff; --accent-mid: #0a84ff;
  --accent-soft: color-mix(in srgb, var(--accent) 14%, transparent);
  --accent-glow: color-mix(in srgb, var(--accent) 42%, transparent);
  --gray: #8e8e93; --gray4: #d1d1d6; --gray5: #e5e5ea; --gray6: #f2f2f7;
  --safe-t: env(safe-area-inset-top, 0px); --safe-b: env(safe-area-inset-bottom, 0px);
  --tab-h: 49px;
  --spring: cubic-bezier(0.32, 0.72, 0, 1);
  --spring-bounce: cubic-bezier(0.34, 1.56, 0.64, 1);
  --spring-elastic: cubic-bezier(0.28, 1.2, 0.32, 1);
  --spring-dock: cubic-bezier(0.32, 0.72, 0, 1);
  --dock-size: 60px;
  --dock-item: 50px;
  --dock-pad: 5px;
  --fab-size: 60px;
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
  font-size: 17px; color: var(--label); background: var(--bg); -webkit-font-smoothing: antialiased; overflow-x: hidden;
}
@keyframes fadeUp { from { opacity: 0; transform: translateY(12px); } to { opacity: 1; transform: translateY(0); } }
@keyframes fadeIn { from { opacity: 0; } to { opacity: 1; } }
@keyframes scaleIn { from { opacity: 0; transform: scale(0.92); } to { opacity: 1; transform: scale(1); } }
@keyframes numberFlash { 0% { transform: scale(1); } 40% { transform: scale(1.08); } 100% { transform: scale(1); } }
@keyframes rowOut { to { opacity: 0; transform: translateX(-40px); height: 0; margin: 0; padding-top: 0; padding-bottom: 0; } }
@keyframes pulse { 0%,100% { transform: scale(1); } 50% { transform: scale(1.04); } }
@keyframes pageInRight { from { opacity: 0; transform: translateX(28px) scale(0.98); } to { opacity: 1; transform: translateX(0) scale(1); } }
@keyframes pageInLeft { from { opacity: 0; transform: translateX(-28px) scale(0.98); } to { opacity: 1; transform: translateX(0) scale(1); } }
@keyframes pageOutLeft { from { opacity: 1; transform: translateX(0) scale(1); } to { opacity: 0; transform: translateX(-20px) scale(0.98); } }
@keyframes pageOutRight { from { opacity: 1; transform: translateX(0) scale(1); } to { opacity: 0; transform: translateX(20px) scale(0.98); } }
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

.nav {
  position: sticky; top: 0; z-index: 50;
  background: color-mix(in srgb, var(--bg) 68%, transparent);
  backdrop-filter: saturate(220%) blur(32px) brightness(1.04);
  -webkit-backdrop-filter: saturate(220%) blur(32px) brightness(1.04);
  border-bottom: 0.5px solid transparent;
  padding-top: var(--safe-t);
  transition: border-color 0.25s, background 0.25s;
}
.nav.scrolled {
  border-bottom-color: color-mix(in srgb, var(--sep) 80%, transparent);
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
.nav-btn:active { opacity: 0.55; transform: scale(0.94); }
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
.large-title { padding: 2px 22px 16px; }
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
  background: linear-gradient(165deg, rgba(255,255,255,0.88) 0%, rgba(255,255,255,0.62) 100%);
  backdrop-filter: saturate(200%) blur(32px);
  -webkit-backdrop-filter: saturate(200%) blur(32px);
  border-radius: var(--r-xl); padding: 24px 20px 18px;
  animation: scaleIn 0.55s var(--spring-bounce) both;
  border: 0.5px solid rgba(255,255,255,0.85);
  box-shadow:
    0 12px 40px rgba(0,0,0,0.07),
    0 2px 8px rgba(0,0,0,0.03),
    inset 0 1px 0 rgba(255,255,255,0.95);
  position: relative;
  overflow: hidden;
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
.month-card:active { transform: scale(0.97); }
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
  border: 1.5px solid var(--accent); cursor: pointer; transition: all 0.22s var(--spring);
}
.chip:active { transform: scale(0.94); }
.chip.active { background: var(--accent); color: #fff; box-shadow: 0 2px 8px var(--accent-glow); }

.group {
  background: rgba(255,255,255,0.78);
  backdrop-filter: blur(20px);
  -webkit-backdrop-filter: blur(20px);
  border-radius: var(--r-md); overflow: hidden;
  border: 0.5px solid rgba(255,255,255,0.55);
  box-shadow: 0 4px 20px rgba(0,0,0,0.04);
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
.cell-delete:active { transform: scale(0.85); background: var(--gray4); }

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
  padding: 0 20px calc(14px + var(--safe-b));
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
  gap: 4px;
  height: var(--dock-size);
  padding: var(--dock-pad);
  box-sizing: border-box;
  border-radius: var(--r-2xl);
  background: rgba(255,255,255,0.62);
  backdrop-filter: saturate(180%) blur(40px) brightness(1.08);
  -webkit-backdrop-filter: saturate(180%) blur(40px) brightness(1.08);
  border: 0.5px solid rgba(255,255,255,0.65);
  box-shadow:
    0 8px 32px rgba(0,0,0,0.12),
    0 2px 8px rgba(0,0,0,0.06),
    inset 0 0.5px 0 rgba(255,255,255,0.8);
  transition: transform 0.25s var(--spring-dock);
  -webkit-transform: translateZ(0);
  transform: translateZ(0);
}
.dock:active { transform: translateZ(0) scale(0.98); }
@media (prefers-color-scheme: dark) {
  html.theme-system .dock {
    background: rgba(40,40,42,0.55);
    border-color: rgba(255,255,255,0.12);
    box-shadow:
      0 8px 32px rgba(0,0,0,0.4),
      0 2px 8px rgba(0,0,0,0.25),
      inset 0 0.5px 0 rgba(255,255,255,0.12);
  }
}
html.theme-dark .dock {
  background: rgba(40,40,42,0.55);
  border-color: rgba(255,255,255,0.12);
  box-shadow:
    0 8px 32px rgba(0,0,0,0.4),
    0 2px 8px rgba(0,0,0,0.25),
    inset 0 0.5px 0 rgba(255,255,255,0.12);
}
.dock-thumb {
  position: absolute;
  top: var(--dock-pad); left: var(--dock-pad);
  width: 56px; height: var(--dock-item);
  border-radius: calc(var(--r-2xl) - 6px);
  background: var(--accent-soft);
  box-shadow: inset 0 0 0 0.5px color-mix(in srgb, var(--accent) 22%, transparent);
  /* 只用 transform 过渡，避免与 animation 抢同一属性（卡顿主因） */
  transition: transform 0.32s var(--spring-dock);
  z-index: 0;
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
  z-index: 1;
  width: 56px; height: var(--dock-item);
  border: none; background: transparent;
  border-radius: calc(var(--r-2xl) - 6px);
  color: var(--label2);
  display: flex; flex-direction: column;
  align-items: center; justify-content: center;
  gap: 2px;
  font-size: 10px; font-weight: 500;
  cursor: pointer;
  transition: color 0.28s var(--spring), transform 0.3s var(--spring-elastic);
}
.dock-item .dock-glyph {
  width: 22px; height: 22px;
  display: flex; align-items: center; justify-content: center;
  transition: transform 0.4s var(--spring-elastic);
}
.dock-item .dock-glyph svg {
  width: 22px; height: 22px;
  stroke: currentColor; fill: none;
  stroke-width: 1.75; stroke-linecap: round; stroke-linejoin: round;
}
.dock-item.active { color: var(--accent); }
.dock-item.active .dock-glyph {
  transform: scale(1.1);
  transition: transform 0.28s var(--spring-dock);
}
.dock-item:active { transform: scale(0.92); }
.dock-item.tap-pulse .dock-glyph { transform: scale(1.16); transition: transform 0.28s var(--spring-dock); }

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
  border: 0.5px solid rgba(255,255,255,0.55);
  background: rgba(255,255,255,0.72);
  color: var(--accent);
  display: flex; align-items: center; justify-content: center;
  cursor: pointer;
  backdrop-filter: blur(20px) saturate(180%);
  -webkit-backdrop-filter: blur(20px) saturate(180%);
  box-shadow:
    0 8px 24px rgba(0,0,0,0.1),
    0 2px 6px rgba(0,0,0,0.06),
    inset 0 1px 0 rgba(255,255,255,0.9);
  transition: transform 0.35s var(--spring-elastic), box-shadow 0.25s, opacity 0.2s;
}
html.theme-dark .fab-secondary {
  background: rgba(44,44,46,0.78);
  border-color: rgba(255,255,255,0.12);
  color: var(--accent-light);
  box-shadow: 0 8px 24px rgba(0,0,0,0.35), inset 0 1px 0 rgba(255,255,255,0.08);
}
.fab-secondary:active { transform: scale(0.86); }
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
  box-shadow:
    0 14px 36px var(--accent-glow),
    0 4px 12px color-mix(in srgb, var(--accent) 25%, transparent),
    inset 0 1px 0 rgba(255,255,255,0.5);
  transition: transform 0.35s var(--spring-elastic), box-shadow 0.28s;
  -webkit-tap-highlight-color: transparent;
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
  background: linear-gradient(180deg, rgba(255,255,255,0.32) 0%, transparent 48%);
  pointer-events: none;
}
.fab:active {
  transform: scale(0.86);
  box-shadow:
    0 4px 14px var(--accent-glow),
    0 2px 6px color-mix(in srgb, var(--accent) 20%, transparent);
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
  padding-bottom: calc(88px + var(--safe-b)) !important;
}


/* period chips */
.period-bar { display: flex; gap: 8px; overflow-x: auto; margin-bottom: 12px; -webkit-overflow-scrolling: touch; scrollbar-width: none; }
.period-bar::-webkit-scrollbar { display: none; }
.period-chip {
  flex-shrink: 0; height: 30px; padding: 0 12px; border-radius: var(--r-pill);
  border: none; background: var(--fill); color: var(--label); font-size: 13px; font-weight: 500;
  cursor: pointer; transition: all 0.22s var(--spring);
}
.period-chip.active { background: var(--label); color: var(--bg); }
.period-chip:active { transform: scale(0.94); }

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
  flex: 1; background: rgba(255,255,255,0.72); backdrop-filter: blur(8px);
  -webkit-backdrop-filter: blur(8px); border-radius: var(--r-lg); padding: 12px 14px;
  border: 0.5px solid rgba(255,255,255,0.55);
}
html.theme-dark .mini-stat { background: rgba(44,44,46,0.65); border-color: rgba(255,255,255,0.08); }
@media (prefers-color-scheme: dark) {
  html.theme-system .mini-stat { background: rgba(44,44,46,0.65); border-color: rgba(255,255,255,0.08); }
}
.mini-stat-label { font-size: 11px; color: var(--label2); }
.mini-stat-value { font-size: 15px; font-weight: 600; margin-top: 2px; font-variant-numeric: tabular-nums; }

.toast-action {
  margin-left: 12px; color: #64d2ff; font-weight: 600; border: none; background: none;
  font-size: 15px; cursor: pointer;
}

/* Pages */
.page {
  display: none;
  will-change: transform, opacity;
}
.page.active { display: block; }
.page.enter-right { animation: pageInRight 0.36s var(--spring) both; }
.page.enter-left { animation: pageInLeft 0.36s var(--spring) both; }
.page.leave-left { display: block; animation: pageOutLeft 0.28s var(--spring) both; pointer-events: none; }
.page.leave-right { display: block; animation: pageOutRight 0.28s var(--spring) both; pointer-events: none; }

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
  background: rgba(255,255,255,0.78);
  backdrop-filter: blur(20px);
  -webkit-backdrop-filter: blur(20px);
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
  transition: all 0.25s var(--spring), transform 0.2s var(--spring-bounce);
}
.opt-chip.active {
  border-color: var(--blue);
  background: color-mix(in srgb, var(--blue) 12%, var(--card));
  color: var(--blue); font-weight: 600;
  animation: chipPop 0.3s var(--spring-bounce);
}
.opt-chip:active { transform: scale(0.95); }

/* Sheet */
.sheet-mask {
  position: fixed; inset: 0; background: rgba(0,0,0,0.4); z-index: 200;
  opacity: 0; pointer-events: none; transition: opacity 0.3s;
}
.sheet-mask.show { opacity: 1; pointer-events: auto; }
.sheet {
  position: fixed; left: 0; right: 0; bottom: 0; max-height: 92vh;
  background: color-mix(in srgb, var(--bg) 88%, transparent);
  backdrop-filter: saturate(180%) blur(40px);
  -webkit-backdrop-filter: saturate(180%) blur(40px);
  border-radius: var(--r-2xl) var(--r-2xl) 0 0; z-index: 201;
  transform: translateY(100%); transition: transform 0.38s var(--spring);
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
  flex: 1; height: 50px; border-radius: var(--r-lg); border: none; background: var(--card);
  font-size: 17px; font-weight: 600; color: var(--label2); cursor: pointer;
  display: flex; align-items: center; justify-content: center; gap: 6px; transition: all 0.25s var(--spring);
}
.type-option:active { transform: scale(0.96); }
.type-option.income.active {
  background: color-mix(in srgb, var(--green) 16%, var(--card)); color: var(--green);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--green) 40%, transparent);
}
.type-option.expend.active {
  background: color-mix(in srgb, var(--red) 16%, var(--card)); color: var(--red);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--red) 40%, transparent);
}
.form-section { background: var(--card); border-radius: var(--r-lg); overflow: hidden; margin-bottom: 16px; }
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
  backdrop-filter: blur(24px) saturate(160%); -webkit-backdrop-filter: blur(24px) saturate(160%);
  border: 0.5px solid rgba(255,255,255,0.12);
  box-shadow: 0 8px 28px rgba(0,0,0,0.2);
}
.toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }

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

@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    animation-duration: 0.01ms !important;
    animation-iteration-count: 1 !important;
    transition-duration: 0.01ms !important;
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
  <div class="section">
    <div class="section-header">
      <span>最近记录</span>
      <span class="section-count" id="list-count"></span>
    </div>
    <div class="search-wrap">
      <span class="search-icon">⌕</span>
      <input class="search-input" id="search" type="search" placeholder="搜索分类或备注" enterkeyhint="search" oninput="onSearch(this.value)">
      <button class="search-clear" id="search-clear" onclick="clearSearch()">×</button>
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
          <div class="set-body"><div class="set-title">外观</div><div class="set-sub">主题 · 强调色</div></div>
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
      <div class="form-row" style="flex-wrap:wrap;min-height:auto;padding-bottom:10px">
        <div class="form-label" style="padding-top:10px">币种</div>
        <div class="opt-chips" id="tx-currency-chips" style="flex:1;justify-content:flex-end;padding:6px 0 0"></div>
        <div id="fx-preview" style="width:100%;text-align:right;font-size:13px;color:var(--label2);padding:4px 0 0"></div>
      </div>
      <div class="form-row">
        <div class="form-label">分类</div>
        <input class="form-field" type="text" id="f-category" placeholder="必填" list="cat-list">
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
  if (!el) return;
  const codes = Object.keys(currencyMeta).length ? Object.keys(currencyMeta) : ['CNY','USD','EUR','GBP','JPY','HKD'];
  el.innerHTML = codes.map(c =>
    '<button type="button" class="opt-chip' + (txCurrency === c ? ' active' : '') +
    '" onclick="setTxCurrency(\'' + c + '\')">' + (currencyMeta[c] ? currencyMeta[c].symbol + c : c) + '</button>'
  ).join('');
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
    btn.onclick = (e) => { e.stopPropagation(); actionFn(); t.classList.remove('show'); };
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
    (navigator.userAgent.includes('a-Shell') || true) ? 'a-Shell / Web' : 'Web';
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
      await load(true);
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
  if (target) target.classList.add('active');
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
  const thumb = document.getElementById('dock-thumb');
  if (!thumb) return;
  // 每项宽 56 + gap 4 = 60；仅改 translate3d，交给 CSS transition（避免 animation 冲突）
  const index = name === 'settings' ? 1 : 0;
  const x = index * 60;
  thumb.style.webkitTransform = 'translate3d(' + x + 'px,0,0)';
  thumb.style.transform = 'translate3d(' + x + 'px,0,0)';
}

function showPage(name) {
  if (name === currentPage) return;
  const prev = currentPage;
  const goingSettings = name === 'settings';
  const home = document.getElementById('page-home');
  const settingsPage = document.getElementById('page-settings');
  const fromEl = prev === 'home' ? home : settingsPage;
  const toEl = goingSettings ? settingsPage : home;

  // 离场
  fromEl.classList.remove('active', 'enter-left', 'enter-right', 'leave-left', 'leave-right', 'page-settings-anim');
  fromEl.classList.add(goingSettings ? 'leave-left' : 'leave-right');

  // Dock 状态 + 滑块
  document.getElementById('tab-list').classList.toggle('active', name === 'home');
  document.getElementById('tab-settings').classList.toggle('active', name === 'settings');
  // 下一帧再移动滑块，避免与页面切换同帧抢合成
  requestAnimationFrame(function() { moveDockThumb(name); });
  const activeTab = document.getElementById(name === 'home' ? 'tab-list' : 'tab-settings');
  if (activeTab) {
    activeTab.classList.remove('tap-pulse');
    requestAnimationFrame(function() { activeTab.classList.add('tap-pulse'); });
  }

  // 入场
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
  }, 160);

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
    '<span onclick="pickCat(\'' + esc(c) + '\')">' + catIcon(c) + ' ' + esc(c) + '</span>'
  ).join('');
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
  currentPeriod = p;
  document.querySelectorAll('.period-chip').forEach(b => b.classList.remove('active'));
  if (el) el.classList.add('active');
  render(true);
}

function setFilter(f, el) {
  currentFilter = f;
  document.querySelectorAll('.segmented button').forEach(b => b.classList.remove('active'));
  el.classList.add('active');
  const i = parseInt(el.dataset.i || 0, 10);
  document.getElementById('seg-thumb').style.transform = 'translateX(' + (i * 100) + '%)';
  render(true);
}
function setCat(c, el) {
  currentCat = c;
  document.querySelectorAll('.chips .chip').forEach(b => b.classList.remove('active'));
  el.classList.add('active');
  render(true);
}
let _searchTimer = null;
function onSearch(v) {
  searchQ = (v || '').trim();
  clearTimeout(_searchTimer);
  _searchTimer = setTimeout(() => render(false), 120);
}
function clearSearch() { document.getElementById('search').value = ''; onSearch(''); }
function pickCat(c) { document.getElementById('f-category').value = c; }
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
  document.getElementById('ocr-mask').classList.add('show');
  document.getElementById('ocr-sheet').classList.add('show');
  setOcrType('支出');
  loadOcrInbox(true);
}
function closeOcr() {
  document.getElementById('ocr-mask').classList.remove('show');
  document.getElementById('ocr-sheet').classList.remove('show');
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
  document.body.classList.add('sheet-open');
  document.getElementById('mask').classList.add('show');
  document.getElementById('sheet').classList.add('show');
  const fab = document.getElementById('fab-add');
  if (fab) {
    // 先播弹性，再切到打开态（避免 animation 与 inline transform 抢同一帧）
    fab.classList.remove('bounce', 'open');
    void fab.offsetWidth;
    fab.classList.add('bounce');
    setTimeout(function() {
      fab.classList.remove('bounce');
      fab.classList.add('open');
      fab.style.transform = '';
    }, 420);
  }
  setTimeout(function() {
    var a = document.getElementById('f-amount');
    if (a) a.focus();
  }, 380);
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
  document.body.classList.add('sheet-open');
  document.getElementById('mask').classList.add('show');
  document.getElementById('sheet').classList.add('show');
  const fab = document.getElementById('fab-add');
  if (fab) { fab.classList.remove('bounce'); fab.classList.add('open'); fab.style.transform = ''; }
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
  document.body.classList.remove('sheet-open');
  document.getElementById('mask').classList.remove('show');
  document.getElementById('sheet').classList.remove('show');
  const fab = document.getElementById('fab-add');
  if (fab) {
    fab.style.transform = '';
    fab.classList.remove('bounce', 'open');
  }
  setSheetBusy(false);
  editingId = null;
  // 收起键盘
  try { document.activeElement && document.activeElement.blur(); } catch (e) {}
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
          toast('已删除', '撤销', async () => {
            try {
              const r = await api('/restore', {
                method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({ bill: lastDeleted })
              });
              if (r.ok) { lastDeleted = null; toast('已撤销'); await load(true); }
              else toast(r.message || '撤销失败');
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
  document.body.classList.add('sheet-open');
  document.getElementById('mask').classList.add('show');
  document.getElementById('sheet').classList.add('show');
  const fab = document.getElementById('fab-add');
  if (fab) { fab.classList.remove('bounce'); fab.classList.add('open'); fab.style.transform = ''; }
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
document.getElementById('seg-thumb').style.transform = 'translateX(0%)';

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


def open_browser(url):
    if is_ashell():
        try:
            import subprocess
            subprocess.run(["internalbrowser", url], timeout=5)
            return True
        except Exception:
            pass
    try:
        webbrowser.open(url)
        return True
    except Exception:
        return False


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
    print(f"数据文件：{DB_FILE}")
    print(f"设置文件：{SETTINGS_FILE}")
    print("正在启动图形界面…")
    # 加快端口复用，减少 TIME_WAIT 导致的二次启动失败
    try:
        ThreadingHTTPServer.allow_reuse_address = True
    except Exception:
        pass
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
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
        server.shutdown()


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
