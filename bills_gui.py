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



def load_settings():
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        merged = dict(DEFAULT_SETTINGS)
        merged.update({k: v for k, v in data.items() if k in DEFAULT_SETTINGS})
        return merged
    except Exception:
        return dict(DEFAULT_SETTINGS)


def save_settings(data):
    merged = dict(DEFAULT_SETTINGS)
    merged.update({k: v for k, v in data.items() if k in DEFAULT_SETTINGS})
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(merged, f, ensure_ascii=False, indent=2)
    return merged


def init_db():
    conn = sqlite3.connect(DB_FILE)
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


def get_rates(force=False):
    """带缓存的汇率。rates[code] = 1 base 可兑换多少 code。"""
    settings = load_settings()
    base = (settings.get("base_currency") or "CNY").upper()
    cache = load_rates_cache()
    now_ts = datetime.now().timestamp()
    if (
        not force
        and cache.get("base") == base
        and cache.get("rates")
        and now_ts - float(cache.get("ts") or 0) < 3600
    ):
        return cache
    rates, date_str, source = fetch_rates(base)
    # 合并缓存里旧数据，避免某 API 缺币种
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



def get_all_bills():
    settings = load_settings()
    base = (settings.get("base_currency") or "CNY").upper()
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        "SELECT id, type, category, amount, note, created_at, "
        "COALESCE(currency, ''), COALESCE(rate, 1.0) FROM bills ORDER BY id DESC"
    )
    rows = c.fetchall()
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


def get_stats():
    # 所有汇总按本位币：amount * rate
    expr = "amount * COALESCE(NULLIF(rate, 0), 1)"
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(f"SELECT SUM({expr}) FROM bills WHERE type='收入'")
    income = c.fetchone()[0] or 0
    c.execute(f"SELECT SUM({expr}) FROM bills WHERE type='支出'")
    expend = c.fetchone()[0] or 0
    month_prefix = datetime.now().strftime("%Y-%m")
    c.execute(f"SELECT SUM({expr}) FROM bills WHERE type='收入' AND created_at LIKE ?", (month_prefix + "%",))
    m_income = c.fetchone()[0] or 0
    c.execute(f"SELECT SUM({expr}) FROM bills WHERE type='支出' AND created_at LIKE ?", (month_prefix + "%",))
    m_expend = c.fetchone()[0] or 0
    c.execute("SELECT COUNT(*) FROM bills")
    count = c.fetchone()[0] or 0
    today = datetime.now().date()
    week_start = today.fromordinal(today.toordinal() - today.weekday())
    week_prefix = week_start.strftime("%Y-%m-%d")
    c.execute(f"SELECT SUM({expr}) FROM bills WHERE type='支出' AND created_at >= ?", (week_prefix,))
    w_expend = c.fetchone()[0] or 0
    c.execute(f"SELECT SUM({expr}) FROM bills WHERE type='收入' AND created_at >= ?", (week_prefix,))
    w_income = c.fetchone()[0] or 0
    c.execute(
        f"SELECT category, SUM({expr}) as s FROM bills WHERE type='支出' "
        "GROUP BY category ORDER BY s DESC LIMIT 8"
    )
    top_cats = [{"category": r[0], "amount": round(r[1], 2)} for r in c.fetchall()]
    day_of_month = max(1, datetime.now().day)
    daily_avg = round(m_expend / day_of_month, 2) if m_expend else 0
    today_str = datetime.now().strftime("%Y-%m-%d")
    c.execute(f"SELECT SUM({expr}) FROM bills WHERE type='支出' AND created_at LIKE ?", (today_str + "%",))
    today_expend = c.fetchone()[0] or 0
    c.execute("SELECT COUNT(*) FROM bills WHERE created_at LIKE ?", (today_str + "%",))
    today_count = c.fetchone()[0] or 0
    conn.close()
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
        "today_count": today_count,
        "count": count,
    }


def get_categories():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("SELECT DISTINCT category FROM bills ORDER BY category")
    cats = [r[0] for r in c.fetchall()]
    conn.close()
    return cats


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
  --gray: #8e8e93; --gray4: #d1d1d6; --gray5: #e5e5ea; --gray6: #f2f2f7;
  --safe-t: env(safe-area-inset-top, 0px); --safe-b: env(safe-area-inset-bottom, 0px);
  --tab-h: 49px;
  --spring: cubic-bezier(0.32, 0.72, 0, 1);
  --spring-bounce: cubic-bezier(0.34, 1.4, 0.64, 1);
  /* 统一圆角体系 */
  --r-xs: 8px;
  --r-sm: 12px;
  --r-md: 16px;
  --r-lg: 20px;
  --r-xl: 24px;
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
@keyframes dockPop { 0% { transform: scale(1); } 40% { transform: scale(1.14); } 100% { transform: scale(1); } }
@keyframes sectionIn { from { opacity: 0; transform: translateY(16px); } to { opacity: 1; transform: translateY(0); } }
@keyframes switchOn { from { transform: scale(0.9); opacity: 0.6; } to { transform: scale(1); opacity: 1; } }
@keyframes chipPop { 0% { transform: scale(0.85); opacity: 0; } 100% { transform: scale(1); opacity: 1; } }

.nav {
  position: sticky; top: 0; z-index: 50;
  background: color-mix(in srgb, var(--bg) 72%, transparent);
  backdrop-filter: saturate(200%) blur(28px) brightness(1.05);
  -webkit-backdrop-filter: saturate(200%) blur(28px) brightness(1.05);
  border-bottom: 0.5px solid color-mix(in srgb, var(--sep) 70%, transparent);
  padding-top: var(--safe-t);
}
.nav-bar { height: 44px; display: flex; align-items: center; justify-content: space-between; padding: 0 16px; }
.nav-title { font-size: 17px; font-weight: 600; letter-spacing: -0.41px; opacity: 0; transition: opacity 0.2s; }
.nav-title.show { opacity: 1; }
.nav-btn {
  border: none; background: none; color: var(--blue); font-size: 17px; padding: 8px 0;
  cursor: pointer; min-width: 44px; transition: opacity 0.15s, transform 0.15s;
}
.nav-btn:active { opacity: 0.4; transform: scale(0.96); }
.nav-btn.bold { font-weight: 600; }
.large-title { padding: 0 16px 8px; }
.large-title h1 { font-size: 34px; font-weight: 700; letter-spacing: 0.37px; line-height: 41px; }
.scroll { padding-bottom: calc(var(--tab-h) + var(--safe-b) + 28px); }

.hero {
  margin: 8px 16px 16px;
  background: rgba(255,255,255,0.72);
  backdrop-filter: saturate(180%) blur(24px);
  -webkit-backdrop-filter: saturate(180%) blur(24px);
  border-radius: var(--r-lg); padding: 22px 18px 16px;
  animation: scaleIn 0.5s var(--spring-bounce) both;
  border: 0.5px solid rgba(255,255,255,0.7);
  box-shadow: 0 8px 28px rgba(0,0,0,0.06), inset 0 0.5px 0 rgba(255,255,255,0.9);
}
html.theme-dark .hero {
  background: rgba(44,44,46,0.72);
  border-color: rgba(255,255,255,0.1);
  box-shadow: 0 8px 28px rgba(0,0,0,0.3), inset 0 0.5px 0 rgba(255,255,255,0.1);
}
@media (prefers-color-scheme: dark) {
  html.theme-system .hero {
    background: rgba(44,44,46,0.72);
    border-color: rgba(255,255,255,0.1);
    box-shadow: 0 8px 28px rgba(0,0,0,0.3), inset 0 0.5px 0 rgba(255,255,255,0.1);
  }
}
.hero-label { font-size: 13px; color: var(--label2); margin-bottom: 4px; }
.hero-balance {
  font-size: 42px; font-weight: 700; letter-spacing: 0.3px; font-variant-numeric: tabular-nums; line-height: 1.1;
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
  backdrop-filter: blur(16px);
  -webkit-backdrop-filter: blur(16px);
  border-radius: var(--r-md); padding: 12px 14px;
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
  width: 100%; height: 36px; border: none; border-radius: var(--r-sm); background: var(--fill);
  padding: 0 12px 0 34px; font-size: 17px; color: var(--label); outline: none; -webkit-appearance: none;
  transition: background 0.2s, box-shadow 0.2s;
}
.search-input:focus { background: var(--card); box-shadow: 0 0 0 2px color-mix(in srgb, var(--blue) 35%, transparent); }
.search-icon { position: absolute; left: 10px; top: 50%; transform: translateY(-50%); color: var(--label3); font-size: 15px; pointer-events: none; }
.search-clear {
  position: absolute; right: 8px; top: 50%; transform: translateY(-50%); width: 20px; height: 20px;
  border-radius: 50%; border: none; background: var(--gray); color: #fff; font-size: 12px;
  display: none; align-items: center; justify-content: center; cursor: pointer;
}

.segmented { display: flex; background: var(--fill); border-radius: var(--r-sm); padding: 2px; margin-bottom: 12px; position: relative; }
.segmented button {
  flex: 1; border: none; background: transparent; padding: 7px 0; font-size: 13px; font-weight: 500;
  color: var(--label); border-radius: var(--r-xs); cursor: pointer; position: relative; z-index: 1;
}
.seg-thumb {
  position: absolute; top: 2px; bottom: 2px; width: calc(33.333% - 1.33px); background: var(--card); border-radius: var(--r-xs);
  box-shadow: 0 1px 3px rgba(0,0,0,0.12), 0 1px 1px rgba(0,0,0,0.04);
  transition: transform 0.3s var(--spring); z-index: 0;
}

.chips { display: flex; gap: 8px; overflow-x: auto; padding: 0 0 8px; margin-bottom: 8px; -webkit-overflow-scrolling: touch; scrollbar-width: none; }
.chips::-webkit-scrollbar { display: none; }
.chip {
  flex-shrink: 0; height: 30px; padding: 0 13px; border-radius: var(--r-pill); font-size: 13px; font-weight: 500;
  display: inline-flex; align-items: center; background: var(--card); color: var(--blue);
  border: 1.5px solid var(--blue); cursor: pointer; transition: all 0.22s var(--spring);
}
.chip:active { transform: scale(0.94); }
.chip.active { background: var(--blue); color: #fff; box-shadow: 0 2px 8px color-mix(in srgb, var(--blue) 35%, transparent); }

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
  display: flex; align-items: center; min-height: 56px; padding: 10px 16px; position: relative; gap: 12px;
  transition: background 0.15s; touch-action: pan-y;
}
.cell:active { background: var(--gray5); }
.cell.leaving { animation: rowOut 0.28s var(--spring) forwards; overflow: hidden; }
.cell:not(.first)::before {
  content: ""; position: absolute; left: 60px; right: 0; top: 0; height: 0.5px; background: var(--sep);
}
.cell-icon {
  width: 36px; height: 36px; border-radius: var(--r-sm); display: flex; align-items: center; justify-content: center;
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
  width: 64px; height: 64px; border-radius: var(--r-md); background: var(--gray5); display: flex;
  align-items: center; justify-content: center; font-size: 30px; margin: 0 auto 14px;
  animation: pulse 2.4s ease-in-out infinite;
}
.empty-title { font-size: 17px; font-weight: 600; margin-bottom: 4px; }
.empty-desc { font-size: 15px; color: var(--label2); }

/* —— iOS 27 Liquid Glass Dock (左下) + FAB (右下) —— */
.dock-wrap {
  position: fixed;
  left: 0; right: 0; bottom: 0;
  z-index: 100;
  pointer-events: none;
  padding: 0 20px calc(12px + var(--safe-b));
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
}
.dock {
  position: relative;
  pointer-events: auto;
  display: flex;
  align-items: center;
  gap: 4px;
  padding: 6px;
  border-radius: var(--r-xl);
  background: rgba(255,255,255,0.55);
  backdrop-filter: saturate(180%) blur(40px) brightness(1.08);
  -webkit-backdrop-filter: saturate(180%) blur(40px) brightness(1.08);
  border: 0.5px solid rgba(255,255,255,0.65);
  box-shadow:
    0 8px 32px rgba(0,0,0,0.12),
    0 2px 8px rgba(0,0,0,0.06),
    inset 0 0.5px 0 rgba(255,255,255,0.8);
  transition: transform 0.3s var(--spring), box-shadow 0.3s;
}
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
  top: 6px; left: 6px;
  width: 56px; height: 48px;
  border-radius: var(--r-lg);
  background: rgba(0,122,255,0.14);
  box-shadow: inset 0 0 0 0.5px rgba(0,122,255,0.18);
  transition: transform 0.38s var(--spring);
  z-index: 0;
  pointer-events: none;
}
html.theme-dark .dock-thumb { background: rgba(10,132,255,0.22); }
@media (prefers-color-scheme: dark) {
  html.theme-system .dock-thumb { background: rgba(10,132,255,0.22); }
}
.dock-item {
  position: relative;
  z-index: 1;
  width: 56px; height: 48px;
  border: none; background: transparent;
  border-radius: var(--r-lg);
  color: var(--label2);
  display: flex; flex-direction: column;
  align-items: center; justify-content: center;
  gap: 2px;
  font-size: 10px; font-weight: 500;
  cursor: pointer;
  transition: color 0.28s var(--spring), transform 0.2s var(--spring);
}
.dock-item .dock-glyph {
  width: 22px; height: 22px;
  display: flex; align-items: center; justify-content: center;
  transition: transform 0.35s var(--spring-bounce);
}
.dock-item .dock-glyph svg {
  width: 22px; height: 22px;
  stroke: currentColor; fill: none;
  stroke-width: 1.75; stroke-linecap: round; stroke-linejoin: round;
}
.dock-item.active { color: var(--blue); }
.dock-item.active .dock-glyph {
  transform: scale(1.12);
  animation: dockPop 0.4s var(--spring-bounce);
}
.dock-item:active { transform: scale(0.9); }
.dock-item.tap-pulse .dock-glyph { animation: dockPop 0.4s var(--spring-bounce); }

/* FAB 记一笔 */
.fab {
  pointer-events: auto;
  width: 60px; height: 60px;
  border-radius: var(--r-pill);
  border: none;
  background: linear-gradient(145deg, #0a84ff 0%, #007aff 45%, #0066d6 100%);
  color: #fff;
  font-size: 32px;
  font-weight: 300;
  line-height: 1;
  display: flex; align-items: center; justify-content: center;
  cursor: pointer;
  box-shadow:
    0 10px 28px rgba(0,122,255,0.4),
    0 4px 10px rgba(0,122,255,0.25),
    inset 0 1px 0 rgba(255,255,255,0.35);
  border: 0.5px solid rgba(255,255,255,0.25);
  transition: transform 0.25s var(--spring-bounce), box-shadow 0.25s;
  position: relative;
  overflow: hidden;
}
.fab::after {
  content: "";
  position: absolute; inset: 0;
  border-radius: inherit;
  background: linear-gradient(180deg, rgba(255,255,255,0.28) 0%, transparent 50%);
  pointer-events: none;
}
.fab:active {
  transform: scale(0.88);
  box-shadow:
    0 4px 14px rgba(0,122,255,0.35),
    0 2px 6px rgba(0,122,255,0.2);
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
  flex: 1; background: rgba(255,255,255,0.65); backdrop-filter: blur(16px);
  -webkit-backdrop-filter: blur(16px); border-radius: var(--r-md); padding: 10px 12px;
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
  width: 30px; height: 30px; border-radius: var(--r-xs); display: flex; align-items: center; justify-content: center;
  font-size: 15px; color: #fff; flex-shrink: 0;
}
.set-icon.blue { background: var(--blue); }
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
  background: var(--fill); border-radius: var(--r-sm); padding: 12px 14px;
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
  border-radius: var(--r-xl) var(--r-xl) 0 0; z-index: 201;
  transform: translateY(100%); transition: transform 0.38s var(--spring);
  display: flex; flex-direction: column; overflow: hidden;
  border-top: 0.5px solid rgba(255,255,255,0.4);
  box-shadow: 0 -8px 40px rgba(0,0,0,0.12);
}
.sheet.show { transform: translateY(0); }
.sheet-nav {
  flex-shrink: 0; height: 56px; display: flex; align-items: center; justify-content: space-between;
  padding: 0 16px;
  background: transparent;
  border-bottom: 0.5px solid var(--sep);
}
.sheet-nav-title { font-size: 17px; font-weight: 600; letter-spacing: -0.41px; }
.sheet-body { flex: 1; overflow-y: auto; padding: 20px 16px calc(20px + var(--safe-b)); -webkit-overflow-scrolling: touch; }

.type-picker { display: flex; gap: 10px; margin-bottom: 18px; }
.type-option {
  flex: 1; height: 50px; border-radius: var(--r-md); border: none; background: var(--card);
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
.form-section { background: var(--card); border-radius: var(--r-md); overflow: hidden; margin-bottom: 16px; }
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
.form-field:focus { color: var(--blue); }
.suggest { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 18px; }
.suggest span {
  height: 34px; padding: 0 14px; border-radius: var(--r-pill); background: var(--card); font-size: 15px;
  color: var(--blue); display: inline-flex; align-items: center; cursor: pointer;
  transition: transform 0.15s, background 0.15s;
}
.suggest span:active { transform: scale(0.94); background: var(--gray5); }
.btn-block {
  width: 100%; height: 52px; border: none; border-radius: var(--r-md); background: var(--blue); color: #fff;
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
</style>
</head>
<body>

<!-- ===== 主页：账目 ===== -->
<div class="page active" id="page-home">
<header class="nav" id="nav">
  <div class="nav-bar">
    <button class="nav-btn" onclick="openOcr()">识图</button>
    <div class="nav-title" id="nav-title">YSBills</div>
    <button class="nav-btn bold" onclick="openAdd()">记一笔</button>
  </div>
  <div class="large-title"><h1>YSBills</h1></div>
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
<header class="nav">
  <div class="nav-bar">
    <span style="min-width:44px"></span>
    <div class="nav-title show">设置</div>
    <span style="min-width:44px"></span>
  </div>
  <div class="large-title"><h1>设置</h1></div>
</header>
<div class="scroll settings-page">
  <div class="set-section">
    <div class="set-section-title">外观</div>
    <div class="set-group">
      <div class="set-row static">
        <div class="set-icon blue">Aa</div>
        <div class="set-body"><div class="set-title">主题</div><div class="set-sub">跟随系统或手动选择</div></div>
      </div>
      <div class="set-row static" style="padding-top:0;padding-bottom:14px">
        <div class="opt-chips" id="theme-chips" style="width:100%"></div>
      </div>
    </div>
  </div>

  <div class="set-section">
    <div class="set-section-title">记账</div>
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

  <div class="set-section">
    <div class="set-section-title">列表与预算</div>
    <div class="set-group">
      <div class="set-row static">
        <div class="set-icon blue">↕</div>
        <div class="set-body"><div class="set-title">排序方式</div></div>
      </div>
      <div class="set-row static" style="padding-top:0;padding-bottom:14px">
        <div class="opt-chips" id="sort-chips" style="width:100%"></div>
      </div>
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

  <div class="set-section">
    <div class="set-section-title">快捷分类</div>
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

  <div class="set-section">
    <div class="set-section-title">数据</div>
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
      <div class="set-row static">
        <div class="set-icon gray">#</div>
        <div class="set-body"><div class="set-title">记录总数</div></div>
        <div class="set-value" id="set-count">0</div>
      </div>
      <div class="set-row" onclick="confirmClear()">
        <div class="set-icon red">⌫</div>
        <div class="set-body"><div class="set-title" style="color:var(--red)">清空全部记录</div><div class="set-sub">不可恢复，请先导出备份</div></div>
        <span class="set-chevron">›</span>
      </div>
    </div>
  </div>


  <div class="set-section">
    <div class="set-section-title">识图记账</div>
    <div class="set-group">
      <div class="set-row" onclick="openOcr()">
        <div class="set-icon purple">⌁</div>
        <div class="set-body"><div class="set-title">打开识图记账</div><div class="set-sub">粘贴 OCR 文本或读取收件箱</div></div>
        <span class="set-chevron">›</span>
      </div>
    </div>
  </div>

  <div class="set-section">
    <div class="set-section-title">使用教程</div>
    <div class="set-group">
      <div class="set-row" onclick="toggleGuide('g-install')">
        <div class="set-icon blue">1</div>
        <div class="set-body"><div class="set-title">安装为 a-Shell 命令</div><div class="set-sub">输入 ysbills 即可启动</div></div>
        <span class="set-chevron" id="chev-g-install">›</span>
      </div>
      <div class="guide-panel" id="g-install">
        <div class="guide-body">
          <p>1. 将 <code>bills_gui.py</code> 与 <code>bills</code> 放在同一目录（如 Documents）</p>
          <p>2. 在 a-Shell 执行：</p>
          <pre>cd ~/Documents
sh bills --install
export PATH="$HOME/Documents/bin:$PATH"</pre>
          <p>3. 之后可直接输入：</p>
          <pre>ysbills          # 打开图形界面
ysbills help     # 查看命令帮助</pre>
          <p>若重启后找不到命令，把上面的 <code>export PATH=...</code> 再执行一次，或写入 a-Shell 启动配置。</p>
        </div>
      </div>

      <div class="set-row" onclick="toggleGuide('g-gui')">
        <div class="set-icon green">2</div>
        <div class="set-body"><div class="set-title">图形界面怎么用</div><div class="set-sub">记账 · 筛选 · 编辑</div></div>
        <span class="set-chevron" id="chev-g-gui">›</span>
      </div>
      <div class="guide-panel" id="g-gui">
        <div class="guide-body">
          <p><b>记一笔</b>：点右下角蓝色 ＋</p>
          <p><b>编辑</b>：点列表中的某一条</p>
          <p><b>删除</b>：点条目右侧 ×，删除后几秒内可撤销</p>
          <p><b>筛选</b>：时间（今天/本周/本月）+ 收入/支出 + 分类标签 + 搜索</p>
          <p><b>预算</b>：在设置里填写「月度支出预算」，首页显示进度条</p>
          <p><b>导航</b>：左下 Dock 切换「账目 / 设置」</p>
        </div>
      </div>

      <div class="set-row" onclick="toggleGuide('g-fx')">
        <div class="set-icon orange">3</div>
        <div class="set-body"><div class="set-title">多货币与汇率</div><div class="set-sub">本位币 · 实时换算</div></div>
        <span class="set-chevron" id="chev-g-fx">›</span>
      </div>
      <div class="guide-panel" id="g-fx">
        <div class="guide-body">
          <p>1. 在设置中选择<strong>本位币</strong>（统计、结余按此汇总）</p>
          <p>2. 记一笔时选择<strong>交易币种</strong>，输入金额后会显示换算预览</p>
          <p>3. 入账时锁定当时汇率，历史记录不随行情波动</p>
          <p>4. 点「刷新汇率」可强制更新（默认缓存约 1 小时）</p>
          <p>5. 「显示符号」仅影响界面符号，可与本位币不同</p>
        </div>
      </div>

      <div class="set-row" onclick="toggleGuide('g-ocr')">
        <div class="set-icon purple">4</div>
        <div class="set-body"><div class="set-title">快捷指令截图记账</div><div class="set-sub">OCR → 自动填单</div></div>
        <span class="set-chevron" id="chev-g-ocr">›</span>
      </div>
      <div class="guide-panel" id="g-ocr">
        <div class="guide-body">
          <p><b>推荐快捷指令流程</b></p>
          <p>1. 动作：截屏 或 选择照片</p>
          <p>2. 动作：从输入提取文字</p>
          <p>3. 动作：存储文件 → 保存到与本程序相同目录，文件名：</p>
          <pre>ocr_inbox.txt</pre>
          <p>4. 打开本程序 → 左上角「识图」或本页入口</p>
          <p>5. 点「读取收件箱」→ 检查解析结果 → 确认记账</p>
          <p>也可把提取文字拷到剪贴板，在识图页长按粘贴。</p>
          <p>命令行等价：</p>
          <pre>ysbills ocr          # 只预览
ysbills ocr-save     # 解析并入账</pre>
        </div>
      </div>

      <div class="set-row" onclick="toggleGuide('g-cli')">
        <div class="set-icon gray">5</div>
        <div class="set-body"><div class="set-title">命令行速查</div><div class="set-sub">bills add / list / stats …</div></div>
        <span class="set-chevron" id="chev-g-cli">›</span>
      </div>
      <div class="guide-panel" id="g-cli">
        <div class="guide-body">
          <pre>ysbills
ysbills add 28.5 -c 餐饮 -n 美团
ysbills add 12 -u USD -c 购物
ysbills list 20
ysbills stats
ysbills export
ysbills rates
ysbills help</pre>
          <p><code>-t 收入|支出</code>　<code>-c 分类</code>　<code>-n 备注</code>　<code>-u 币种</code></p>
        </div>
      </div>

      <div class="set-row" onclick="toggleGuide('g-files')">
        <div class="set-icon green">6</div>
        <div class="set-body"><div class="set-title">数据文件说明</div><div class="set-sub">备份与路径</div></div>
        <span class="set-chevron" id="chev-g-files">›</span>
      </div>
      <div class="guide-panel" id="g-files">
        <div class="guide-body">
          <p><code>account.db</code> — 账本数据库（可与原版 bills.py 共用）</p>
          <p><code>settings.json</code> — 主题、本位币、预算等设置</p>
          <p><code>rates_cache.json</code> — 汇率缓存</p>
          <p><code>export_bill.csv</code> — 导出/导入的 CSV</p>
          <p><code>ocr_inbox.txt</code> — 快捷指令 OCR 收件箱</p>
          <p>备份时复制整个目录即可。</p>
        </div>
      </div>
    </div>
  </div>

  <div class="set-section">
    <div class="set-section-title">关于</div>
    <div class="set-group">
      <div class="set-row static">
        <div class="set-icon blue">i</div>
        <div class="set-body"><div class="set-title">版本</div></div>
        <div class="set-value" id="set-version">1.6.0</div>
      </div>
      <div class="set-row static">
        <div class="set-icon green">◉</div>
        <div class="set-body"><div class="set-title">运行环境</div></div>
        <div class="set-value" id="set-env">a-Shell</div>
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
  <button class="fab" id="fab-add" onclick="openAdd()" aria-label="记一笔">＋</button>
</div>

<div class="sheet-mask" id="mask" onclick="closeSheet()"></div>
<div class="sheet" id="sheet">
  <div class="sheet-nav">
    <button class="nav-btn" onclick="closeSheet()">取消</button>
    <div class="sheet-nav-title" id="sheet-title">记一笔</div>
    <button class="nav-btn bold" id="btn-save" onclick="saveBill()">完成</button>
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
    <button class="nav-btn" onclick="closeOcr()">关闭</button>
    <div class="sheet-nav-title">识图记账</div>
    <button class="nav-btn bold" onclick="applyOcrParse()">填入</button>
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
      if (res.rates) ratesInfo = res.rates;
      renderSettingsUI();
      if (key === 'currency' || key === 'sort_by' || key === 'month_budget' || key === 'base_currency') {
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

function moveDockThumb(name) {
  const thumb = document.getElementById('dock-thumb');
  if (!thumb) return;
  // 0 = 账目, 1 = 设置；每项宽 56 + gap 4
  const index = name === 'settings' ? 1 : 0;
  thumb.style.transform = 'translateX(' + (index * 60) + 'px)';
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
  moveDockThumb(name);
  const activeTab = document.getElementById(name === 'home' ? 'tab-list' : 'tab-settings');
  activeTab.classList.remove('tap-pulse');
  void activeTab.offsetWidth;
  activeTab.classList.add('tap-pulse');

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
      renderSettingsUI();
    }
    currentPage = name;
    window.scrollTo(0, 0);
  }, 160);

  closeSheet();
}

async function load(animate) {
  try {
    const data = await api('/state');
    bills = data.bills || [];
    stats = data.stats || {};
    categories = data.categories || [];
    if (data.settings) {
      settings = data.settings;
      applyTheme(settings.theme);
    }
    if (data.rates) ratesInfo = data.rates;
    if (data.currency_meta) currencyMeta = data.currency_meta;
    if (!txCurrency) txCurrency = baseCode();
    render(animate !== false);
    if (currentPage === 'settings') renderSettingsUI();
  } catch (e) {
    document.getElementById('bill-list').innerHTML =
      '<div class="empty"><div class="empty-icon">!</div><div class="empty-title">无法连接</div><div class="empty-desc">请确认服务仍在运行</div></div>';
  }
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
      (searchQ ? '没有匹配的结果' : '点下方「记一笔」开始记账') + '</div></div>';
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
    const animStyle = doAnim ? 'animation:fadeUp 0.4s ' + (delay * 0.03) + 's var(--spring) both' : '';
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
function onSearch(v) {
  searchQ = (v || '').trim();
  document.getElementById('search-clear').style.display = searchQ ? 'flex' : 'none';
  render(false);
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
  document.getElementById('mask').classList.add('show');
  document.getElementById('sheet').classList.add('show');
  const fab = document.getElementById('fab-add');
  if (fab) fab.style.transform = 'scale(0.92) rotate(45deg)';
  setTimeout(() => document.getElementById('f-amount').focus(), 380);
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
  document.getElementById('mask').classList.add('show');
  document.getElementById('sheet').classList.add('show');
  const fab = document.getElementById('fab-add');
  if (fab) fab.style.transform = 'scale(0.92) rotate(45deg)';
}

function closeSheet() {
  document.getElementById('mask').classList.remove('show');
  document.getElementById('sheet').classList.remove('show');
  const fab = document.getElementById('fab-add');
  if (fab) fab.style.transform = '';
  editingId = null;
}

async function saveBill() {
  const amount = parseFloat(document.getElementById('f-amount').value);
  const category = document.getElementById('f-category').value.trim();
  const note = document.getElementById('f-note').value.trim();
  if (!amount || amount <= 0) { toast('请输入有效金额'); return; }
  if (!category) { toast('请输入分类'); return; }
  const btn = document.getElementById('btn-save');
  btn.disabled = true;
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
      closeSheet(); showSuccess(); await load(true);
    }
    else toast(res.message || '保存失败');
  } catch (e) { toast('网络错误'); }
  btn.disabled = false;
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
  document.getElementById('mask').classList.add('show');
  document.getElementById('sheet').classList.add('show');
}

async function doExport() {
  try {
    const res = await api('/export', { method: 'POST' });
    if (res.ok) toast('已导出到 ' + (res.file || 'export_bill.csv'));
    else toast(res.message || '导出失败');
  } catch (e) { toast('网络错误'); }
}

window.addEventListener('scroll', () => {
  const t = document.getElementById('nav-title');
  if (t) t.classList.toggle('show', window.scrollY > 40);
}, { passive: true });

document.getElementById('seg-thumb').style.transform = 'translateX(0%)';
load(true);
setInterval(() => load(false), 8000);
</script>
</body>
</html>
'''


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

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
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj):
        self._send(200, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")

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
            self._send(200, PAGE_HTML, "text/html; charset=utf-8")
            return
        if rest == "/api/state":
            s = load_settings()
            s["_version"] = APP_VERSION
            self._json({
                "bills": get_all_bills(),
                "stats": get_stats(),
                "categories": get_categories(),
                "settings": s,
                "rates": get_rates(force=False),
                "currency_meta": CURRENCY_META,
            })
            return
        if rest == "/api/rates":
            force = "force=1" in (self.path.split("?")[1] if "?" in self.path else "")
            rates = get_rates(force=force)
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
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    server.daemon_threads = True
    url = f"http://127.0.0.1:{PORT}/{SECRET_KEY}/"
    print(f"地址：{url}")
    print("提示：在 a-Shell 中按 Ctrl+C 可退出\n")

    def open_later():
        import time
        time.sleep(0.4)
        open_browser(url)

    threading.Thread(target=open_later, daemon=True).start()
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
