#!/usr/bin/env python3
"""右側追強動能 選股訊號掃描器

每天收盤後：
  1. 從證交所抓上市股票每日行情（自動累積歷史資料）
  2. 檢查大盤濾網（加權指數是否站上均線）
  3. 找出「突破前高 + 爆量」的訊號股，算出建議停損價與建議股數
  4. 檢查 holdings.csv 裡的持倉是否跌破移動停損
  5. 產生手機看的儀表板 docs/index.html

只產生訊號，不會下單。
"""
import csv
import datetime as dt
import html
import json
import math
import os
import re
import sys
import time
import urllib.request

import pandas as pd

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(ROOT, "data")
DOCS_DIR = os.path.join(ROOT, "docs")
PRICES_CSV = os.path.join(DATA_DIR, "prices.csv")
TAIEX_CSV = os.path.join(DATA_DIR, "taiex.csv")
HOLIDAYS_TXT = os.path.join(DATA_DIR, "no_trade_dates.txt")
RUNLOG_JSON = os.path.join(DATA_DIR, "run_log.json")
HOLDINGS_CSV = os.path.join(ROOT, "holdings.csv")
CONFIG_JSON = os.path.join(ROOT, "config.json")

TPE = dt.timezone(dt.timedelta(hours=8))
UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "application/json,text/plain,*/*",
}
KEEP_TRADING_DAYS = 90
REQUEST_PAUSE_SEC = 3.5  # 證交所有流量限制，請求之間要停一下

DEFAULT_CONFIG = {
    "capital": 1000000,
    "risk_per_trade_pct": 1.0,
    "max_positions": 5,
    "breakout_lookback": 20,
    "volume_ratio_min": 2.0,
    "min_change_pct": 2.0,
    "min_price": 10,
    "min_avg_value_million": 50,
    "stop_max_pct": 7.0,
    "trail_ma": 10,
    "market_ma": 20,
    "watch_within_pct": 3.0,
    "backfill_calendar_days": 100,
}

RUN_LOG = []


def log(msg):
    now = dt.datetime.now(TPE).strftime("%H:%M")
    RUN_LOG.append(f"{now}  {msg}")
    print(f"[{now}] {msg}", flush=True)


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_JSON):
        with open(CONFIG_JSON, encoding="utf-8") as f:
            cfg.update(json.load(f))
    return cfg


def today_tpe():
    override = os.environ.get("SCANNER_TODAY")
    if override:
        return dt.datetime.strptime(override, "%Y-%m-%d").date()
    return dt.datetime.now(TPE).date()


# ---------------------------------------------------------------- 抓資料

class FetchError(Exception):
    pass


def num(s):
    if s is None:
        return math.nan
    s = re.sub(r"<[^>]*>", "", str(s)).replace(",", "").strip()
    if s in ("", "--", "---", "X", "除權息", "除息", "除權"):
        return math.nan
    try:
        return float(s)
    except ValueError:
        return math.nan


def http_json(url, tries=3):
    mock_dir = os.environ.get("SCANNER_MOCK_DIR")
    if mock_dir:  # 測試用：從本機檔案讀取
        m = re.search(r"date=(\d{4})/?(\d{2})/?(\d{2})", url)
        key = "".join(m.groups())
        if "emerging" in url:
            key = "emg_" + re.search(r"code=(\w+)", url).group(1) + "_" + key[:6]
        elif "tpex" in url:
            key = "tpex_" + key
        path = os.path.join(mock_dir, f"{key}.json")
        if not os.path.exists(path):
            return {"stat": "很抱歉，沒有符合條件的資料!"}
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    last_err = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(6 * (i + 1))
    print(f"  連線失敗：{url} ({last_err})", flush=True)
    return None


def iter_tables(j):
    if isinstance(j.get("tables"), list):
        for t in j["tables"]:
            yield t.get("title", ""), t.get("fields") or [], t.get("data") or []
    else:  # 舊版格式：fields1/data1 ...
        for k in j:
            if k.startswith("fields"):
                n = k[len("fields"):]
                yield j.get("subtitle" + n, ""), j.get(k) or [], j.get("data" + n) or []


def parse_mi_index(j, day):
    stocks, taiex = [], None
    for _title, fields, data in iter_tables(j):
        fields = [str(f).strip() for f in fields]
        if "證券代號" in fields and "收盤價" in fields and "最高價" in fields:
            ix = {f: fields.index(f) for f in fields}
            for row in data:
                code = str(row[ix["證券代號"]]).strip()
                if not (len(code) == 4 and code.isdigit() and code[0] != "0"):
                    continue  # 只留普通股，排除 ETF 等
                stocks.append({
                    "date": day.isoformat(),
                    "code": code,
                    "name": str(row[ix["證券名稱"]]).strip(),
                    "open": num(row[ix["開盤價"]]),
                    "high": num(row[ix["最高價"]]),
                    "low": num(row[ix["最低價"]]),
                    "close": num(row[ix["收盤價"]]),
                    "volume": num(row[ix["成交股數"]]),
                    "value": num(row[ix["成交金額"]]),
                })
        elif "收盤指數" in fields:
            ci = fields.index("收盤指數")
            for row in data:
                if str(row[0]).strip() == "發行量加權股價指數":
                    taiex = num(row[ci])
    if not stocks:
        return None
    return stocks, taiex


def fetch_day(day):
    """回傳 (stocks, taiex)；當天沒開盤回傳 None；連不上則丟 FetchError。"""
    ds = day.strftime("%Y%m%d")
    urls = [
        f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={ds}&type=ALLBUT0999&response=json",
        f"https://www.twse.com.tw/exchangeReport/MI_INDEX?response=json&date={ds}&type=ALLBUT0999",
    ]
    reached = False
    for u in urls:
        j = http_json(u)
        if j is None:
            continue
        reached = True
        if j.get("stat") != "OK":
            return None
        parsed = parse_mi_index(j, day)
        if parsed:
            return parsed
    if not reached:
        raise FetchError(f"{day} 連不上證交所")
    raise FetchError(f"{day} 資料格式無法解析")


def fetch_tpex_day(day):
    """上櫃股票每日收盤行情；沒資料回傳 None；連不上則丟 FetchError。"""
    ds = day.strftime("%Y/%m/%d")
    j = http_json(f"https://www.tpex.org.tw/www/zh-tw/afterTrading/otc?date={ds}&type=EW&response=json")
    if j is None:
        raise FetchError(f"{day} 連不上櫃買中心")
    stocks = []
    for _title, fields, data in iter_tables(j):
        fields = [re.sub(r"<[^>]*>", "", str(f)).strip() for f in fields]
        if "代號" not in fields or "收盤" not in fields:
            continue
        ix = {f: fields.index(f) for f in fields}
        for row in data:
            code = str(row[ix["代號"]]).strip()
            if not (len(code) == 4 and code.isdigit() and code[0] != "0"):
                continue
            stocks.append({
                "date": day.isoformat(),
                "code": code,
                "name": str(row[ix["名稱"]]).strip(),
                "open": num(row[ix["開盤"]]),
                "high": num(row[ix["最高"]]),
                "low": num(row[ix["最低"]]),
                "close": num(row[ix["收盤"]]),
                "volume": num(row[ix["成交股數"]]),
                "value": num(row[ix["成交金額(元)"]]),
                "market": "上櫃",
            })
    return stocks or None


def fetch_emerging(code, today):
    """興櫃個股最近兩個月的每日成交均價（興櫃沒有收盤價）。回傳 (名稱, Series) 或 None。"""
    rows, name = [], ""
    first = today.replace(day=1)
    for m in [(first - dt.timedelta(days=1)).replace(day=1), first]:
        j = http_json(f"https://www.tpex.org.tw/www/zh-tw/emerging/historical?date={m.strftime('%Y/%m/%d')}&code={code}&response=json")
        time.sleep(0 if os.environ.get("SCANNER_MOCK_DIR") else 1.5)
        if not j or str(j.get("stat", "")).lower() != "ok":
            continue
        for t in j.get("tables") or []:
            sub = str(t.get("subtitle", "")).split()
            if len(sub) >= 3 and sub[1] == code:
                name = sub[2]
            for r in t.get("data") or []:
                parts = str(r[0]).split("/")
                price = num(r[5])
                if len(parts) == 3 and not math.isnan(price) and price > 0:
                    d = dt.date(int(parts[0]) + 1911, int(parts[1]), int(parts[2]))
                    rows.append((d.isoformat(), price))
    if not rows:
        return None
    return name, pd.Series(dict(sorted(rows)))


def read_lines(path):
    if not os.path.exists(path):
        return set()
    with open(path, encoding="utf-8") as f:
        return {ln.strip() for ln in f if ln.strip()}


def update_history(cfg, today):
    os.makedirs(DATA_DIR, exist_ok=True)
    prices = pd.read_csv(PRICES_CSV, dtype={"code": str}) if os.path.exists(PRICES_CSV) else pd.DataFrame()
    taiex = pd.read_csv(TAIEX_CSV) if os.path.exists(TAIEX_CSV) else pd.DataFrame(columns=["date", "close"])
    if len(prices):
        if "market" not in prices.columns:
            prices["market"] = "上市"
        prices["market"] = prices["market"].fillna("上市")
    holidays = read_lines(HOLIDAYS_TXT)
    start = today - dt.timedelta(days=int(cfg["backfill_calendar_days"]))

    def missing_dates(market):
        have = set(prices.loc[prices["market"] == market, "date"].unique()) if len(prices) else set()
        out, d = [], start
        while d <= today:
            if d.weekday() < 5 and d.isoformat() not in have and d.isoformat() not in holidays:
                out.append(d)
            d += dt.timedelta(days=1)
        if have:  # 已經有歷史時，只補最近缺的日期（第一次執行才會整段回補）
            latest = max(have)
            out = [x for x in out if x.isoformat() > latest]
        return out

    todo_twse, todo_tpex = missing_dates("上市"), missing_dates("上櫃")
    if todo_twse or todo_tpex:
        log(f"要下載 上市 {len(todo_twse)} 天、上櫃 {len(todo_tpex)} 天的行情")
    pause = 0 if os.environ.get("SCANNER_MOCK_DIR") else REQUEST_PAUSE_SEC
    new_rows, new_taiex, new_holidays, failures = [], [], [], 0
    for i, d in enumerate(todo_twse):
        if i:
            time.sleep(pause)
        try:
            res = fetch_day(d)
        except FetchError as e:
            failures += 1
            log(f"⚠ {e}")
            continue
        if res is None:
            if d < today:  # 今天可能只是還沒公布，不記成休市
                new_holidays.append(d.isoformat())
            else:
                log("今天的行情尚未公布或休市，先用前一個交易日的資料")
            continue
        stocks, idx = res
        for s in stocks:
            s["market"] = "上市"
        new_rows.extend(stocks)
        if idx is not None and not math.isnan(idx):
            new_taiex.append({"date": d.isoformat(), "close": idx})
    for d in todo_tpex:
        if d.isoformat() in new_holidays:
            continue
        time.sleep(pause)
        try:
            stocks = fetch_tpex_day(d)
        except FetchError as e:
            failures += 1
            log(f"⚠ {e}")
            continue
        if stocks:
            new_rows.extend(stocks)

    if new_rows:
        prices = pd.concat([prices, pd.DataFrame(new_rows)], ignore_index=True)
    if new_taiex:
        taiex = pd.concat([taiex, pd.DataFrame(new_taiex)], ignore_index=True)
    if new_holidays:
        with open(HOLIDAYS_TXT, "a", encoding="utf-8") as f:
            f.write("\n".join(new_holidays) + "\n")
    if not len(prices):
        raise SystemExit("沒有任何行情資料，請稍後再試（可能是證交所連線被擋）。")

    prices = prices.drop_duplicates(["date", "code"], keep="last")
    keep_dates = sorted(prices["date"].unique())[-KEEP_TRADING_DAYS:]
    prices = prices[prices["date"].isin(keep_dates)].sort_values(["date", "code"])
    taiex = taiex.drop_duplicates("date", keep="last")
    taiex = taiex[taiex["date"].isin(keep_dates)].sort_values("date")
    prices.to_csv(PRICES_CSV, index=False)
    taiex.to_csv(TAIEX_CSV, index=False)
    if new_rows:
        log(f"資料更新完成，共 {len(keep_dates)} 個交易日" + (f"（{failures} 天下載失敗）" if failures else ""))
    return prices, taiex


# ---------------------------------------------------------------- 計算

def tick_size(p):
    if p < 10:
        return 0.01
    if p < 50:
        return 0.05
    if p < 100:
        return 0.1
    if p < 500:
        return 0.5
    if p < 1000:
        return 1.0
    return 5.0


def round_down_tick(p):
    t = tick_size(p)
    return round(math.floor(p / t + 1e-9) * t, 2)


def fmt_price(p):
    if p is None or (isinstance(p, float) and math.isnan(p)):
        return "–"
    return f"{p:,.2f}".rstrip("0").rstrip(".") if p < 1000 else f"{p:,.0f}"


def market_filter(taiex, cfg):
    n = int(cfg["market_ma"])
    s = taiex.set_index("date")["close"].astype(float)
    if len(s) < n:
        return {"ok": None, "close": s.iloc[-1] if len(s) else math.nan, "ma": math.nan,
                "text": f"資料不足（需 {n} 天）"}
    ma = s.rolling(n).mean()
    ok = bool(s.iloc[-1] > ma.iloc[-1])
    rising = bool(ma.iloc[-1] > ma.iloc[-2]) if len(ma.dropna()) > 1 else None
    return {"ok": ok, "close": s.iloc[-1], "ma": ma.iloc[-1], "rising": rising,
            "text": "通過" if ok else "未通過"}


def analyze(prices, cfg):
    wide = {c: prices.pivot(index="date", columns="code", values=c).sort_index()
            for c in ["open", "high", "low", "close", "volume", "value"]}
    names = prices.sort_values("date").groupby("code")["name"].last()
    close, high, vol, val = wide["close"], wide["high"], wide["volume"], wide["value"]
    L = int(cfg["breakout_lookback"])
    last = close.index[-1]

    prior_high = high.shift(1).rolling(L, min_periods=L).max().iloc[-1]
    avg_vol = vol.shift(1).rolling(20, min_periods=15).mean().iloc[-1]
    avg_val = val.rolling(20, min_periods=15).mean().iloc[-1]
    ma20 = close.rolling(20, min_periods=20).mean().iloc[-1]
    ma_tr = close.rolling(int(cfg["trail_ma"]), min_periods=int(cfg["trail_ma"])).mean()
    prev_close = close.shift(1).iloc[-1]

    df = pd.DataFrame({
        "name": names,
        "open": wide["open"].iloc[-1], "high": high.iloc[-1], "low": wide["low"].iloc[-1],
        "close": close.iloc[-1], "prev": prev_close, "volume": vol.iloc[-1],
        "prior_high": prior_high, "avg_vol": avg_vol, "avg_val": avg_val, "ma20": ma20,
        "ma_trail": ma_tr.iloc[-1],
    })
    df = df[df["close"].notna()]
    df["chg"] = (df["close"] / df["prev"] - 1) * 100
    df["vr"] = df["volume"] / df["avg_vol"]
    liquid = (df["close"] >= cfg["min_price"]) & (df["avg_val"] >= cfg["min_avg_value_million"] * 1e6)

    sig = df[liquid
             & (df["close"] > df["prior_high"])
             & (df["vr"] >= cfg["volume_ratio_min"])
             & (df["chg"] >= cfg["min_change_pct"])
             & (df["close"] > df["ma20"])].copy()
    sig = sig.sort_values("vr", ascending=False)

    risk_budget = cfg["capital"] * cfg["risk_per_trade_pct"] / 100
    per_pos_cap = cfg["capital"] / max(1, int(cfg["max_positions"]))
    rows = []
    for code, r in sig.iterrows():
        stop = round_down_tick(max(r["low"], r["close"] * (1 - cfg["stop_max_pct"] / 100)))
        if stop >= r["close"]:
            stop = round_down_tick(r["close"] - tick_size(r["close"]))
        per_share = r["close"] - stop
        shares = int(min(risk_budget / per_share, per_pos_cap / r["close"])) if per_share > 0 else 0
        rows.append({
            "code": code, "name": r["name"], "close": r["close"], "chg": r["chg"], "vr": r["vr"],
            "prior_high": r["prior_high"], "stop": stop,
            "stop_pct": (stop / r["close"] - 1) * 100, "shares": shares,
            "limit_up": r["chg"] >= 9.4,
        })

    gap = (df["prior_high"] / df["close"] - 1) * 100
    watch = df[liquid & ~df.index.isin(sig.index) & (gap >= 0) & (gap <= cfg["watch_within_pct"])
               & (df["close"] > df["ma20"]) & (df["vr"] >= 1.0)].copy()
    watch["gap"] = gap
    watch = watch.sort_values("gap").head(12)
    watch_rows = [{"code": c, "name": r["name"], "close": r["close"], "chg": r["chg"],
                   "vr": r["vr"], "prior_high": r["prior_high"], "gap": r["gap"]}
                  for c, r in watch.iterrows()]

    scanned = int((df["avg_vol"].notna()).sum())
    return {"last": last, "scanned": scanned, "liquid": int(liquid.sum()), "signals": rows,
            "watch": watch_rows, "close_wide": close, "ma_trail_wide": ma_tr, "names": names}


def read_holdings():
    if not os.path.exists(HOLDINGS_CSV):
        return []
    out = []
    with open(HOLDINGS_CSV, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            code = (r.get("code") or "").strip()
            if not code or code.startswith("#"):
                continue
            out.append({
                "code": code,
                "shares": 0 if math.isnan(num(r.get("shares"))) else int(num(r.get("shares"))),
                "cost": num(r.get("cost")),
                "entry_date": (r.get("entry_date") or "").strip(),
                "initial_stop": num(r.get("initial_stop")),
            })
    return out


def check_holdings(holdings, res, cfg, today):
    close, ma_tr, names = res["close_wide"], res["ma_trail_wide"], res["names"]
    n_tr = int(cfg["trail_ma"])
    out = []
    for h in holdings:
        code = h["code"]
        note = ""
        if code in close.columns and not pd.isna(close[code].iloc[-1]):
            series = close[code].dropna()
            m = ma_tr[code].iloc[-1]
            name = names.get(code, "")
        else:
            emg = fetch_emerging(code, today)
            if emg is None:
                out.append({**h, "name": "", "missing": True})
                continue
            name, series = emg
            m = series.rolling(n_tr).mean().iloc[-1] if len(series) >= n_tr else math.nan
            note = "興櫃·均價"
        price = float(series.iloc[-1])
        cost = h["cost"]
        init = h["initial_stop"]
        if math.isnan(init) and not math.isnan(cost):
            init = round_down_tick(cost * (1 - cfg["stop_max_pct"] / 100))
        stop, raised = init, False
        if not math.isnan(m) and not math.isnan(cost) and m > cost and m > (init if not math.isnan(init) else -1):
            stop, raised = round_down_tick(m), True
        days = None
        if h["entry_date"]:
            try:
                days = (dt.date.fromisoformat(str(series.index[-1])) - dt.date.fromisoformat(h["entry_date"].replace(".", "-").replace("/", "-"))).days
            except ValueError:
                days = None
        pnl = (price / cost - 1) * 100 if cost and not math.isnan(cost) else math.nan
        out.append({**h, "name": name, "price": price, "pnl": pnl, "stop": stop,
                    "raised": raised, "days": days, "missing": False, "mkt_note": note,
                    "sell": (not math.isnan(stop)) and price < stop,
                    "pnl_amt": (price - cost) * h["shares"] if not math.isnan(cost) else math.nan})
    return out


# ---------------------------------------------------------------- 儀表板

CSS = """
*{box-sizing:border-box}body{margin:0;background:#141414;color:#e8e8e8;
font-family:-apple-system,"PingFang TC","Noto Sans TC","Microsoft JhengHei",sans-serif;
font-size:15px;line-height:1.45}
.wrap{max-width:560px;margin:0 auto;padding:18px 14px 40px}
h1{font-size:20px;margin:4px 0 2px}.sub{color:#9a9a9a;font-size:13px}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin:14px 0}
.chip{padding:5px 11px;border-radius:9px;font-size:13px;background:#262626;color:#cfcfcf}
.chip.ok{background:#16351f;color:#5fd47c}.chip.bad{background:#3a1717;color:#ff7b7b}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.card{background:#1d1d1d;border-radius:14px;padding:13px 14px}
.label{color:#9a9a9a;font-size:13px}.big{font-size:26px;font-weight:600;margin-top:2px}
h2{font-size:16px;margin:22px 0 8px}
.list{background:#1d1d1d;border-radius:14px;overflow:hidden}
.row{padding:12px 14px;border-top:1px solid #2a2a2a}.row:first-child{border-top:none}
.top{display:flex;justify-content:space-between;gap:8px;align-items:baseline}
.nm{font-size:16px}.meta{color:#9a9a9a;font-size:13px;margin-top:3px}
.up{color:#ff6b6b}.dn{color:#4cd07a}.warn{color:#f2b84b}
.tag{white-space:nowrap;font-size:12px;padding:2px 7px;border-radius:6px;background:#2c2c2c;color:#cfcfcf;margin-left:6px}
.tag.sell{background:#16351f;color:#5fd47c}.tag.buy{background:#3a1717;color:#ff7b7b}
.empty{padding:14px;color:#8a8a8a}
.log{font-family:ui-monospace,Menlo,monospace;font-size:13px;color:#b5b5b5;white-space:pre-wrap}
.note{color:#7d7d7d;font-size:12px;margin-top:26px}
"""


def e(s):
    return html.escape(str(s))


def signed(v, digits=1):
    if v is None or math.isnan(v):
        return "–"
    return f"{v:+.{digits}f}%"


def updown(v):
    if v is None or math.isnan(v):
        return ""
    return "up" if v > 0 else ("dn" if v < 0 else "")


def render(res, mkt, holds, cfg, log_lines):
    p = []
    last = res["last"]
    gen = dt.datetime.now(TPE).strftime("%Y-%m-%d %H:%M")
    if mkt["ok"] is True:
        mchip = '<span class="chip ok">大盤濾網 通過</span>'
    elif mkt["ok"] is False:
        mchip = '<span class="chip bad">大盤濾網 未通過（不建議新進場）</span>'
    else:
        mchip = f'<span class="chip">大盤濾網 {e(mkt["text"])}</span>'

    p.append(f'<h1>右側追強動能 · 選股訊號</h1><div class="sub">資料日期 {e(last)} · 產生於 {e(gen)}</div>')
    p.append(f'<div class="chips">{mchip}<span class="chip">只出訊號，不自動下單</span></div>')

    sell_n = sum(1 for h in holds if h.get("sell"))
    p.append('<div class="grid">')
    p.append(f'<div class="card"><div class="label">加權指數</div><div class="big">{fmt_price(mkt["close"])}</div>'
             f'<div class="sub">{int(cfg["market_ma"])} 日均線 {fmt_price(mkt["ma"])}</div></div>')
    p.append(f'<div class="card"><div class="label">今日訊號</div><div class="big">{len(res["signals"])} 檔</div>'
             f'<div class="sub">持倉 {len(holds)} / {int(cfg["max_positions"])} 檔'
             + (f' · <span class="warn">{sell_n} 檔該出場</span>' if sell_n else "") + '</div></div>')
    p.append('</div>')

    # 持倉
    p.append('<h2>目前持倉</h2><div class="list">')
    if not holds:
        p.append('<div class="empty">還沒有持倉。在 holdings.csv 填入就會顯示停損追蹤。</div>')
    for h in holds:
        if h["missing"]:
            p.append(f'<div class="row"><div class="nm">{e(h["code"])}</div>'
                     f'<div class="meta">找不到行情（請確認代號）</div></div>')
            continue
        tag = '<span class="tag sell">跌破停損，明日賣出</span>' if h["sell"] else (
            '<span class="tag">停損已上移</span>' if h["raised"] else "")
        note = f' <span class="tag">{e(h["mkt_note"])}</span>' if h.get("mkt_note") else ""
        days = f' · 持有 {h["days"]} 天' if h["days"] is not None else ""
        p.append(
            f'<div class="row"><div class="top"><div class="nm">{e(h["code"])} {e(h["name"])} · {h["shares"]:,} 股{tag}{note}</div>'
            f'<div class="{updown(h["pnl"])}">{signed(h["pnl"])}</div></div>'
            f'<div class="meta">成本 {fmt_price(h["cost"])} · 現價 {fmt_price(h["price"])} · 停損 {fmt_price(h["stop"])}{days}</div></div>')
    p.append('</div>')

    # 訊號
    p.append('<h2>明日可考慮買進（突破 + 爆量）</h2><div class="list">')
    if not res["signals"]:
        p.append('<div class="empty">今天沒有符合條件的股票。</div>')
    elif mkt["ok"] is False:
        p.append('<div class="empty warn">大盤濾網未通過，以下僅供觀察。</div>')
    for s in res["signals"]:
        lu = ' <span class="tag">漲停，明日可能買不到</span>' if s["limit_up"] else ""
        p.append(
            f'<div class="row"><div class="top"><div class="nm"><span class="tag buy" style="margin:0 6px 0 0">買進</span>'
            f'{e(s["code"])} {e(s["name"])}{lu}</div><div class="{updown(s["chg"])}">{signed(s["chg"])}</div></div>'
            f'<div class="meta">收盤 {fmt_price(s["close"])} · 突破 {int(cfg["breakout_lookback"])} 日高 {fmt_price(s["prior_high"])} · 量 {s["vr"]:.1f} 倍</div>'
            f'<div class="meta">建議停損 {fmt_price(s["stop"])}（{signed(s["stop_pct"])}）· 建議 {s["shares"]:,} 股</div></div>')
    p.append('</div>')

    # 觀察
    p.append('<h2>觀察名單（接近突破）</h2><div class="list">')
    if not res["watch"]:
        p.append('<div class="empty">沒有接近突破的股票。</div>')
    for w in res["watch"]:
        p.append(
            f'<div class="row"><div class="top"><div class="nm">{e(w["code"])} {e(w["name"])}</div>'
            f'<div class="{updown(w["chg"])}">{signed(w["chg"])}</div></div>'
            f'<div class="meta">收盤 {fmt_price(w["close"])} · 距前高 {fmt_price(w["prior_high"])} 還差 {w["gap"]:.1f}% · 量 {w["vr"]:.1f} 倍</div></div>')
    p.append('</div>')

    p.append('<h2>執行紀錄</h2><div class="card log">' + e("\n".join(log_lines[-12:])) + '</div>')

    p.append(
        f'<div class="note">條件：收盤突破前 {int(cfg["breakout_lookback"])} 日最高價、成交量 ≥ 20 日均量 {cfg["volume_ratio_min"]} 倍、'
        f'漲幅 ≥ {cfg["min_change_pct"]}%、站上 20 日線、股價 ≥ {cfg["min_price"]} 元、20 日均成交額 ≥ {cfg["min_avg_value_million"]} 百萬。'
        f'停損取當日最低價與 -{cfg["stop_max_pct"]}% 較高者；股數以總資金 {cfg["capital"]:,} 元、每筆風險 {cfg["risk_per_trade_pct"]}% 計算。'
        f'持倉獲利後停損上移至 {int(cfg["trail_ma"])} 日均線。資料來源：臺灣證券交易所、證券櫃檯買賣中心；掃描上市＋上櫃普通股，興櫃只追蹤持股並以成交均價計。'
        '本頁為程式依規則產生的訊號，不是投資建議。</div>')

    doc = ('<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">'
           '<meta name="viewport" content="width=device-width,initial-scale=1">'
           '<title>右側追強動能 · 選股訊號</title>'
           f'<style>{CSS}</style></head><body><div class="wrap">' + "".join(p) + '</div></body></html>')
    os.makedirs(DOCS_DIR, exist_ok=True)
    with open(os.path.join(DOCS_DIR, "index.html"), "w", encoding="utf-8") as f:
        f.write(doc)


def save_signals_json(res, mkt, holds):
    def clean(o):
        if isinstance(o, float) and math.isnan(o):
            return None
        if isinstance(o, dict):
            return {k: clean(v) for k, v in o.items()}
        if isinstance(o, list):
            return [clean(v) for v in o]
        if hasattr(o, "item"):
            return o.item()
        return o
    out = {"date": res["last"], "market_filter": mkt["ok"], "taiex": mkt["close"],
           "signals": res["signals"], "watch": res["watch"], "holdings": holds}
    with open(os.path.join(DOCS_DIR, "signals.json"), "w", encoding="utf-8") as f:
        json.dump(clean(out), f, ensure_ascii=False, indent=1)


def main():
    cfg = load_config()
    today = today_tpe()
    prices, taiex = update_history(cfg, today)
    n_days = prices["date"].nunique()
    if n_days < int(cfg["breakout_lookback"]) + 1:
        log(f"歷史資料只有 {n_days} 天，至少要 {int(cfg['breakout_lookback']) + 1} 天才能判斷突破")
    res = analyze(prices, cfg)
    mkt = market_filter(taiex, cfg)
    holds = check_holdings(read_holdings(), res, cfg, today)
    log(f"掃描 {res['scanned']} 檔（流動性合格 {res['liquid']} 檔）")
    log(f"大盤濾網：{mkt['text']}")
    log(f"產生訊號 {len(res['signals'])} 筆，觀察 {len(res['watch'])} 筆")
    for h in holds:
        if h.get("sell"):
            log(f"{h['code']} 跌破停損 {fmt_price(h['stop'])}，明日賣出")
        elif h.get("raised"):
            log(f"{h['code']} 停損上移至 {fmt_price(h['stop'])}")
    for s in res["signals"]:
        if s["limit_up"]:
            log(f"{s['code']} 收漲停，明日開盤可能買不到")

    history = []
    if os.path.exists(RUNLOG_JSON):
        with open(RUNLOG_JSON, encoding="utf-8") as f:
            history = json.load(f)
    history = (history + [f"── {res['last']} ──"] + RUN_LOG)[-60:]
    with open(RUNLOG_JSON, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=0)

    render(res, mkt, holds, cfg, [f"── {res['last']} ──"] + RUN_LOG)
    save_signals_json(res, mkt, holds)
    print("完成：docs/index.html", flush=True)


if __name__ == "__main__":
    sys.exit(main())
