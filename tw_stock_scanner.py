"""
台股強弱掃描器 (上市 + 上櫃) — 只做分析，不會下單
================================================================
做什麼:
  1. 從證交所/櫃買公開資料挑出成交值前 N 名的個股 (排除 ETF、權證、低價股)
  2. 用 Yahoo 抓日 K，算 RSI、均線趨勢、量比、20 日突破/跌破、法人買賣超
  3. 給每檔「多分 / 空分」(多+空=100) 與訊號、標籤，輸出成可排序/搜尋的 HTML 報表並自動開啟

安裝:  py -3.12 -m pip install pandas numpy requests      (裝過 ccxt 的話通常都已經有了)
執行:  py -3.12 tw_stock_scanner.py                 # 掃描一次，產生報表並開啟
       py -3.12 tw_stock_scanner.py --loop 10       # 每 10 分鐘自動更新 (網頁每 5 分鐘自動重新整理)
       py -3.12 tw_stock_scanner.py --top 100 --otc-top 40 --no-otc
輸出:  tw_scan_out\\tw_scan.html   (用瀏覽器開；手機可把這個檔案傳到手機用瀏覽器開)

!! 法人資料 (三大法人買賣超) 只有上市個股；上櫃個股沒有這一項，分數會自動改用其他項目換算。
!! 盤中資料 Yahoo 約延遲 10~20 分鐘；法人資料當天盤後才會公布。
!! 分數是規則模型，不是預測；不保證獲利。這不是投資建議，也不是下單程式。
"""
import os
import re
import sys
import json
import time
import math
import argparse
import webbrowser
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np
import pandas as pd
import requests

TZ = timezone(timedelta(hours=8))
HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "tw_scan_out")
CACHE_DIR = os.path.join(OUT_DIR, "cache")
os.makedirs(CACHE_DIR, exist_ok=True)

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/124.0 Safari/537.36",
    "Accept": "application/json,text/plain,*/*",
})

# 備用名單 (證交所清單抓不到時使用)
FALLBACK = {
    "2330": "台積電", "2317": "鴻海", "2454": "聯發科", "2308": "台達電", "2382": "廣達", "2412": "中華電",
    "2881": "富邦金", "2882": "國泰金", "2891": "中信金", "2886": "兆豐金", "2884": "玉山金", "1301": "台塑",
    "1303": "南亞", "2002": "中鋼", "2603": "長榮", "2609": "陽明", "2615": "萬海", "3711": "日月光投控",
    "2303": "聯電", "3034": "聯詠", "2379": "瑞昱", "2357": "華碩", "2395": "研華", "3008": "大立光",
    "3037": "欣興", "2345": "智邦", "6669": "緯穎", "3231": "緯創", "2356": "英業達", "2353": "宏碁",
    "2324": "仁寶", "2301": "光寶科", "2327": "國巨", "2344": "華邦電", "2408": "南亞科", "3443": "創意",
    "3661": "世芯-KY", "5871": "中租-KY", "2880": "華南金", "2885": "元大金", "2892": "第一金", "5880": "合庫金",
    "1216": "統一", "2207": "和泰車", "2912": "統一超", "1101": "台泥", "1326": "台化", "6505": "台塑化",
    "2618": "長榮航", "2610": "華航", "3045": "台灣大", "4904": "遠傳",
}


# ---------------------------------------------------------------- 網路 / 工具
def http_get_json(url, params=None, timeout=20, retries=3):
    """所有網路請求都走這裡 (測試時可整個替換)。"""
    last = None
    for i in range(retries):
        try:
            r = SESSION.get(url, params=params, timeout=timeout)
            if r.status_code == 429:
                time.sleep(2 + 2 * i)
                continue
            r.raise_for_status()
            return r.json()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(0.8 * (i + 1))
    raise last if last else RuntimeError("request failed: " + url)


def num(x):
    try:
        s = str(x).replace(",", "").replace("+", "").strip()
        if s in ("", "--", "-", "X", "None", "nan"):
            return float("nan")
        return float(s)
    except Exception:  # noqa: BLE001
        return float("nan")


def find_key(keys, *cands):
    """先找完全相符 (不分大小寫)，再找包含；找不到回傳 None。"""
    low = {k.lower(): k for k in keys}
    for c in cands:
        if c.lower() in low:
            return low[c.lower()]
    for c in cands:
        for lk, k in low.items():
            if c.lower() in lk:
                return k
    return None


def log(msg):
    print(f"{datetime.now(TZ):%H:%M:%S} {msg}", flush=True)


# ---------------------------------------------------------------- 股票清單
NAME_MAP, MKT_MAP = {}, {}      # 代號 -> 名稱 / 市場 (清單載入後填入，供「額外加入代號」使用)


def _rows_from_open_data(data, mkt):
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        raise ValueError("格式不是預期的清單")
    keys = list(data[0].keys())
    k_code = find_key(keys, "Code", "SecuritiesCompanyCode", "證券代號", "代號")
    k_name = find_key(keys, "Name", "CompanyName", "證券名稱", "名稱")
    k_close = find_key(keys, "ClosingPrice", "Close", "收盤價", "收盤")
    k_val = find_key(keys, "TradeValue", "TransactionAmount", "成交金額")
    k_vol = find_key(keys, "TradeVolume", "TradingShares", "成交股數")
    if not (k_code and k_name):
        raise ValueError("找不到代號/名稱欄位: " + ",".join(keys[:8]))
    out = []
    for r in data:
        code = str(r.get(k_code, "")).strip()
        if not re.fullmatch(r"[1-9]\d{3}", code) or code.startswith("91"):   # 只要 4 碼一般股，排除 ETF/權證/TDR
            continue
        close = num(r.get(k_close)) if k_close else float("nan")
        val = num(r.get(k_val)) if k_val else float("nan")
        if math.isnan(val) and k_vol and not math.isnan(close):
            val = num(r.get(k_vol)) * close
        out.append({"code": code, "name": str(r.get(k_name, "")).strip(), "mkt": mkt,
                    "close": close, "value": val})
    for r in out:
        NAME_MAP[r["code"]], MKT_MAP[r["code"]] = r["name"], mkt
    return out


def build_universe(args):
    items = []
    try:
        data = http_get_json("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL")
        twse = _rows_from_open_data(data, "上市")
        items.append(("上市", twse, args.top))
        log(f"上市清單 {len(twse)} 檔")
    except Exception as e:  # noqa: BLE001
        log(f"[警告] 證交所清單取得失敗 ({str(e)[:80]})，改用內建備用名單")
    if args.otc:
        try:
            data = http_get_json("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes")
            otc = _rows_from_open_data(data, "上櫃")
            items.append(("上櫃", otc, args.otc_top))
            log(f"上櫃清單 {len(otc)} 檔")
        except Exception as e:  # noqa: BLE001
            log(f"[警告] 櫃買清單取得失敗 ({str(e)[:80]})，這次只掃上市")
    uni = []
    for mkt, rows, topn in items:
        ok = [r for r in rows
              if not math.isnan(r["value"]) and r["value"] >= args.min_value * 1e8
              and (math.isnan(r["close"]) or r["close"] >= args.min_price)]
        ok.sort(key=lambda r: r["value"], reverse=True)
        uni += ok[:topn]
    if not uni:
        uni = [{"code": c, "name": n, "mkt": "上市", "close": float("nan"), "value": float("nan")}
               for c, n in FALLBACK.items()]
        log(f"使用備用名單 {len(uni)} 檔")
    return uni


# ---------------------------------------------------------------- 歷史 K 線 (Yahoo)
def fetch_hist(item):
    order = ["TWO", "TW"] if item["mkt"] == "上櫃" else ["TW", "TWO"]
    if not item.get("extra"):
        order = order[:1]                       # 清單內的個股市場已知，不必兩邊都試
    res, last_err = None, None
    for suffix in order:
        try:
            j = http_get_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{item['code']}.{suffix}",
                              {"range": "6mo", "interval": "1d"})
            res = j["chart"]["result"][0]
            item["mkt"] = "上櫃" if suffix == "TWO" else "上市"
            break
        except Exception as e:  # noqa: BLE001
            last_err = e
    if res is None:
        raise last_err or RuntimeError("no data")
    q = res["indicators"]["quote"][0]
    df = pd.DataFrame({
        "date": [datetime.fromtimestamp(t, tz=TZ).date() for t in res["timestamp"]],
        "open": q["open"], "high": q["high"], "low": q["low"], "close": q["close"], "volume": q["volume"],
    }).dropna(subset=["close"])
    df["volume"] = df["volume"].fillna(0)
    df = df.drop_duplicates("date", keep="last").reset_index(drop=True)
    return df


def fetch_all(uni, workers=6):
    out, fails = {}, 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = {pool.submit(fetch_hist, it): it for it in uni}
        done = 0
        for fut in as_completed(jobs):
            it = jobs[fut]
            done += 1
            try:
                df = fut.result()
                if len(df) >= 65:
                    out[it["code"]] = df
                else:
                    fails += 1
            except Exception:  # noqa: BLE001
                fails += 1
            if done % 25 == 0 or done == len(uni):
                log(f"K 線下載 {done}/{len(uni)} (失敗 {fails})")
    return out


# ---------------------------------------------------------------- 三大法人 (上市)
def fetch_t86(date_str):
    """回傳 {code: 三大法人買賣超股數}；當天還沒公布回傳 None。"""
    path = os.path.join(CACHE_DIR, f"T86_{date_str}.json")
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:  # noqa: BLE001
            pass
    j = http_get_json("https://www.twse.com.tw/rwd/zh/fund/T86",
                      {"date": date_str, "selectType": "ALLBUT0999", "response": "json"})
    time.sleep(1.6)                                        # 證交所有請求頻率限制
    if str(j.get("stat", "")).upper() != "OK" or not j.get("data"):
        return None
    fields = [str(x) for x in j["fields"]]
    i_code = next((i for i, x in enumerate(fields) if "代號" in x), 0)
    i_tot = next((i for i, x in enumerate(fields) if "三大法人買賣超" in x), len(fields) - 1)
    res = {}
    for row in j["data"]:
        v = num(row[i_tot])
        if not math.isnan(v):
            res[str(row[i_code]).strip()] = v
    if res:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(res, f)
    return res or None


def load_inst(dates, want=5):
    """從最近的交易日往回找，湊到 want 天法人資料。回傳 {code: [舊→新 的買賣超股數]}。"""
    got = []
    for d in reversed(dates):
        if len(got) >= want:
            break
        try:
            r = fetch_t86(d.strftime("%Y%m%d"))
        except Exception as e:  # noqa: BLE001
            log(f"[警告] 法人資料 {d} 取得失敗 ({str(e)[:60]})")
            continue
        if r:
            got.append(r)
    got.reverse()
    inst = {}
    for r in got:
        for code, v in r.items():
            inst.setdefault(code, []).append(v)
    if got:
        log(f"法人資料 {len(got)} 天")
    else:
        log("[警告] 沒有取得法人資料，分數改用其他項目換算")
    return inst


# ---------------------------------------------------------------- 評分
def rsi_wilder(c, n=14):
    d = c.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = up / dn.replace(0, np.nan)
    return float((100 - 100 / (1 + rs)).fillna(50).iloc[-1])


def session_fraction(last_date):
    """盤中 (09:00–13:30) 且最後一根是今天 → 回傳已過比例，用來把今天的量換算成全日量。"""
    now = datetime.now(TZ)
    if last_date != now.date() or now.weekday() >= 5:
        return 1.0
    mins = (now.hour * 60 + now.minute) - 9 * 60
    if mins <= 0 or mins >= 270:
        return 1.0
    return max(mins / 270.0, 0.08)


def tick_size(p):
    for lim, t in ((10, 0.01), (50, 0.05), (100, 0.1), (500, 0.5), (1000, 1.0)):
        if p < lim:
            return t
    return 5.0


def rt(p):
    t = tick_size(p)
    return round(round(p / t) * t, 2)


def analyze(item, df, inst_list):
    c = df["close"].astype(float).reset_index(drop=True)
    v = df["volume"].astype(float).reset_index(drop=True)
    if len(c) < 65:
        return None
    ma5, ma20, ma60 = c.rolling(5).mean(), c.rolling(20).mean(), c.rolling(60).mean()
    last, prev = float(c.iloc[-1]), float(c.iloc[-2])
    ret1 = (last / prev - 1) * 100
    ret5 = (last / float(c.iloc[-6]) - 1) * 100
    ret10 = (last / float(c.iloc[-11]) - 1) * 100
    ret20 = (last / float(c.iloc[-21]) - 1) * 100
    rsi = rsi_wilder(c)

    base = float(v.iloc[-21:-1].mean())
    vol_today = float(v.iloc[-1]) / session_fraction(df["date"].iloc[-1])
    vr = vol_today / base if base > 0 else 1.0
    hi20, lo20 = float(c.iloc[-21:-1].max()), float(c.iloc[-21:-1].min())
    breakout, breakdown = last > hi20, last < lo20

    # 趨勢 30
    trend = 0.0
    trend += 5 if last > ma5.iloc[-1] else 0
    trend += 10 if last > ma20.iloc[-1] else 0
    trend += 7 if last > ma60.iloc[-1] else 0
    trend += 4 if ma5.iloc[-1] > ma20.iloc[-1] else 0
    trend += 4 if ma20.iloc[-1] > ma20.iloc[-6] else 0
    # 動能 (RSI) 20
    mom = float(np.clip((rsi - 30) / 40, 0, 1)) * 20
    # 量價 20：上漲放量加分、下跌放量扣分
    adj = float(np.clip((vr - 1) / 1.5, -0.33, 1))
    sign = 1 if ret1 > 0.2 else (-1 if ret1 < -0.2 else 0)
    volsc = float(np.clip(10 + 10 * adj * sign, 0, 20))
    # 位置 10
    pos = (last - lo20) / (hi20 - lo20) if hi20 > lo20 else 0.5
    possc = 10.0 if breakout else (0.0 if breakdown else 10 * float(np.clip(pos, 0, 1)))
    # 籌碼 20 (只有上市有)
    has_inst = bool(inst_list) and base > 0
    chip, ratio, net5 = 0.0, 0.0, 0.0
    if has_inst:
        use = inst_list[-5:]
        net5 = float(sum(use))
        ratio = net5 / (base * len(use))
        chip = float(np.clip(10 + ratio / 0.10 * 10, 0, 20))
    raw = trend + mom + volsc + possc + (chip if has_inst else 0)
    long_score = int(round(raw if has_inst else raw / 80 * 100))
    long_score = max(0, min(100, long_score))

    uptrend = last > ma20.iloc[-1] and ma5.iloc[-1] > ma20.iloc[-1]
    downtrend = last < ma20.iloc[-1] and ma5.iloc[-1] < ma20.iloc[-1]
    if long_score >= 75 and uptrend and vr >= 1.0:
        signal = "強勢偏多"
    elif long_score >= 62:
        signal = "偏多"
    elif long_score <= 25 and downtrend:
        signal = "弱勢"
    elif long_score <= 38:
        signal = "偏弱"
    else:
        signal = "中性"

    tags = []
    if breakout and vr >= 1.5:
        tags.append("爆量突破20日高")
    elif breakout:
        tags.append("突破20日高")
    if ret1 > 1 and vr >= 1.5:
        tags.append("量增價漲")
    if ret1 < -2 and vr >= 1.5:
        tags.append("爆量下殺")
    if breakdown:
        tags.append("跌破20日低")
    if last < ma20.iloc[-1] and prev >= ma20.iloc[-2]:
        tags.append("跌破月線")
    if last > ma20.iloc[-1] and prev <= ma20.iloc[-2]:
        tags.append("站上月線")
    if rsi >= 80:
        tags.append("超買")
    if rsi <= 20:
        tags.append("超賣")
    if has_inst and len(inst_list) >= 3 and all(x > 0 for x in inst_list[-3:]):
        tags.append("法人連買")
    if has_inst and len(inst_list) >= 3 and all(x < 0 for x in inst_list[-3:]):
        tags.append("法人連賣")
    if has_inst and ratio >= 0.05 and abs(ret10) <= 3 and last >= float(ma60.iloc[-1]) * 0.97:
        tags.append("潛伏吸籌")

    # ---- 建議做多計畫 (只做多) ----
    h = df["high"].astype(float).reset_index(drop=True).fillna(c)
    lw = df["low"].astype(float).reset_index(drop=True).fillna(c)
    pc_ = c.shift(1)
    tr = pd.concat([h - lw, (h - pc_).abs(), (lw - pc_).abs()], axis=1).max(axis=1)
    atr = float(tr.rolling(14).mean().iloc[-1])
    if not np.isfinite(atr) or atr <= 0:
        atr = last * 0.02
    ext = last / float(ma20.iloc[-1]) - 1
    action, e_lo, e_hi, stop, t1, t2, risk = "觀望", None, None, None, None, None, None
    if signal in ("強勢偏多", "偏多"):
        if signal == "強勢偏多" and uptrend and vr >= 1.0 and rsi < 75 and ext < 0.10:
            action = "可進場"
            e_hi = last
            e_lo = min(last, max(float(ma5.iloc[-1]), last - 0.6 * atr))
        else:
            action = "等拉回"
            e_hi = min(last, float(ma5.iloc[-1]))
            e_lo = min(e_hi, max(float(ma20.iloc[-1]), e_hi - 0.8 * atr))
        stop_ = e_lo - 1.2 * atr
        if (e_hi - stop_) / e_hi > 0.08:
            stop_ = e_hi * 0.92
        R = e_hi - stop_
        e_lo, e_hi, stop = rt(e_lo), rt(e_hi), rt(stop_)
        t1, t2 = rt(e_hi + 1.5 * R), rt(e_hi + 3 * R)
        risk = round((e_hi - stop) / e_hi * 100, 1)

    return {
        "code": item["code"], "name": item["name"], "mkt": item["mkt"],
        "close": round(last, 2), "ret1": round(ret1, 2), "ret5": round(ret5, 2), "ret20": round(ret20, 2),
        "vr": round(vr, 2), "base": round(base), "rsi": round(rsi, 1),
        "inst5": round(net5 / 1000) if has_inst else None,
        "long": long_score, "signal": signal, "tags": tags,
        "action": action, "e_lo": e_lo, "e_hi": e_hi, "stop": stop, "t1": t1, "t2": t2, "risk": risk,
        "up": bool(uptrend), "dn": bool(downtrend),
        "date": str(df["date"].iloc[-1]),
    }


# ---------------------------------------------------------------- 報表
HTML = r"""<!doctype html>
<html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
__REFRESH__
<title>台股強弱掃描</title>
<style>
:root{--bg:#0f1115;--card:#171a21;--line:#272b35;--tx:#e8eaf0;--mut:#8b93a7;--up:#ff5a5f;--dn:#2ecc71}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);font:14px/1.5 -apple-system,"Microsoft JhengHei",sans-serif}
header{padding:14px 16px;border-bottom:1px solid var(--line)}h1{margin:0;font-size:18px}
.sub{color:var(--mut);font-size:12px;margin-top:4px}
.wrap{padding:12px 16px}
.cards{display:grid;grid-template-columns:3fr 2fr;gap:12px}
@media(max-width:900px){.cards{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 12px}
.card h2{margin:0 0 6px;font-size:14px}
.item{display:flex;justify-content:space-between;gap:8px;padding:7px 0;border-top:1px solid var(--line)}
.item:first-of-type{border-top:0}.item b{font-weight:600}.mut{color:var(--mut);font-size:12px}
.plan{font-size:12px;margin-top:2px;color:#c9d0e4}
.up{color:var(--up)}.dn{color:var(--dn)}
.bar{display:flex;gap:8px;margin:14px 0 8px;flex-wrap:wrap}
input,select{background:var(--card);color:var(--tx);border:1px solid var(--line);border-radius:8px;padding:7px 10px;font-size:14px}
.tw{overflow-x:auto;border:1px solid var(--line);border-radius:10px}
table{border-collapse:collapse;width:100%;min-width:1100px}
th,td{padding:7px 9px;text-align:right;white-space:nowrap;border-bottom:1px solid var(--line)}
th{position:sticky;top:0;background:#1d212a;cursor:pointer;font-weight:600;user-select:none}
td:nth-child(1),td:nth-child(2),td:nth-child(3),td:last-child,th:nth-child(1),th:nth-child(2),th:nth-child(3),th:last-child{text-align:left}
.chip{display:inline-block;padding:1px 8px;border-radius:99px;font-size:12px;border:1px solid var(--line)}
.s-強勢偏多{background:#4a1618;color:#ff8a8d;border-color:#7a2327}.s-偏多{background:#2c1b1c;color:#ff9a9d}
.s-偏弱,.s-弱勢{background:#1b2a22;color:#8fbfa3}
.a-可進場{background:#4a1618;color:#ffb3b5;border-color:#7a2327}.a-等拉回{background:#3a2f12;color:#f3d48a;border-color:#6b5a22}.a-觀望{color:var(--mut)}
.st{display:inline-block;padding:1px 8px;border-radius:99px;font-size:12px;border:1px solid var(--line);color:var(--mut)}
.st-進場區內{background:#4a1618;color:#ffb3b5;border-color:#7a2327}.st-低於進場區{background:#3a2f12;color:#f3d48a;border-color:#6b5a22}.st-高於進場區{color:#c9d0e4}
.st-跌破停損{background:#123a23;color:#6fe3a0;border-color:#1c6b3e}.st-到達目標1,.st-到達目標2{background:#4a1618;color:#ff8a8d;border-color:#7a2327}
.tag{display:inline-block;margin-right:4px;padding:0 6px;border-radius:6px;background:#242936;color:#c9d0e4;font-size:12px}
.note{color:var(--mut);font-size:12px;margin:12px 0 24px;line-height:1.7}
</style></head><body>
<header><h1>台股強弱掃描</h1><div class="sub" id="meta"></div></header>
<div class="wrap">
<div class="cards"><div class="card"><h2>最優做多 Top 10 (含建議進場 / 停損 / 目標)</h2><div id="topL"></div></div>
<div class="card"><h2>潛伏吸籌 / 法人連買</h2><div id="topS"></div></div></div>
<div class="bar"><input id="q" placeholder="搜尋代號或名稱" oninput="render()">
<select id="act" onchange="render()"><option value="">全部動作</option><option>可進場</option><option>等拉回</option><option>觀望</option></select>
<select id="sig" onchange="render()"><option value="">全部訊號</option><option>強勢偏多</option><option>偏多</option><option>中性</option><option>偏弱</option><option>弱勢</option></select>
<select id="mk" onchange="render()"><option value="">上市+上櫃</option><option>上市</option><option>上櫃</option></select>
<select id="tg" onchange="render()"><option value="">全部標籤</option><option>潛伏吸籌</option><option>爆量突破20日高</option><option>突破20日高</option><option>量增價漲</option><option>站上月線</option><option>法人連買</option><option>超買</option></select></div>
<div class="tw"><table><thead><tr id="hd"></tr></thead><tbody id="bd"></tbody></table></div>
<div class="note"><b>即時報價：</b>盤中每 15～30 秒更新「收盤 / 漲跌% / 量比 / 現況」，來源為證交所 MIS，有 * 的代表尚未成交 (用買賣價中間值)；多分、進場區、停損、目標仍是每 10 分鐘用日 K 重算一次，進場區不會跟著跳動。<br>
<b>只做多版 (台股不放空)。</b> 台股紅漲綠跌。多分滿分 100：趨勢 30、RSI 動能 20、量價 20、20 日區間位置 10、三大法人 20 (上櫃無法人資料，其餘項目自動換算)。
量比 = 今日量 ÷ 近 20 日均量 (盤中會依時間換算成全日量)。「潛伏吸籌」= 法人近 5 日買超占均量 5% 以上、但近 10 日股價漲跌在 ±3% 內且在季線之上。<br>
<b>動作：</b>「可進場」= 強勢偏多、站穩月線、量比 ≥1、RSI &lt;75 且離月線不到 10%，進場區 = 5 日線附近到現價；「等拉回」= 分數偏多但已偏熱，等回到 5 日線 / 月線附近再看；「觀望」= 不建議做多。<br>
<b>停損</b> = 進場區下緣再下 1.2 倍 ATR (14 日平均真實波幅，最多不超過 8%)；<b>目標1 / 目標2</b> = 以進場上緣計算風險報酬 1.5 倍 / 3 倍。價格已對齊台股升降單位。<br>
分數與價位都是規則模型的參考，不是預測，也不是投資建議；盤中資料可能延遲，下單前請自行確認。</div></div>
<script>
const DATA=__DATA__;const META=__META__;
const COLS=[['code','代號'],['name','名稱'],['mkt','市場'],['close','收盤'],['ret1','漲跌%'],['ret5','5日%'],['ret20','20日%'],['vr','量比'],['rsi','RSI'],['inst5','法人5日(張)'],['long','多分'],['action','動作'],['plan','建議進場區'],['stop','停損'],['t1','目標1'],['t2','目標2'],['risk','風險%'],['st','現況'],['signal','訊號'],['tags','標籤']];
let sk='long',sd=-1;
function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function pc(v){if(v===null||v===undefined)return '<span class="mut">—</span>';return '<span class="'+(v>0?'up':v<0?'dn':'')+'">'+(v>0?'+':'')+v.toFixed(2)+'</span>'}
function dash(v){return (v===null||v===undefined)?'<span class="mut">—</span>':v}
function cell(r,k){const v=r[k];
 if(k==='ret1'||k==='ret5'||k==='ret20')return pc(v);
 if(k==='inst5')return v===null?'<span class="mut">—</span>':'<span class="'+(v>0?'up':v<0?'dn':'')+'">'+v.toLocaleString()+'</span>';
 if(k==='signal')return '<span class="chip s-'+v+'">'+v+'</span>';
 if(k==='action')return '<span class="chip a-'+v+'">'+v+'</span>';
 if(k==='plan')return r.e_lo===null?dash(null):r.e_lo+' ~ '+r.e_hi;
 if(k==='tags')return v.map(t=>'<span class="tag">'+esc(t)+'</span>').join('');
 if(k==='long')return '<b>'+v+'</b>';
 if(k==='stop')return r.stop===null?dash(null):'<span class="dn">'+v+'</span>';
 if(k==='t1'||k==='t2')return v===null?dash(null):'<span class="up">'+v+'</span>';
 if(k==='risk')return v===null?dash(null):v+'%';
 if(k==='st')return v?'<span class="st st-'+v+'">'+v+'</span>':dash(null);
 if(k==='close')return r.live?'<b>'+v+'</b>'+(r.live.tr?'':' <span class="mut">*</span>'):v;
 return esc(v)}
function showTop(el,arr,withPlan){document.getElementById(el).innerHTML=arr.map(r=>'<div class="item"><div><b>'+esc(r.code)+' '+esc(r.name)+'</b> <span class="mut">'+r.mkt+'</span> <span class="chip a-'+r.action+'">'+r.action+'</span><div class="mut">RSI '+r.rsi+' · 量比 '+r.vr+(r.tags.length?' · '+esc(r.tags.slice(0,2).join('/')):'')+'</div>'+(r.st?' <span class="st st-'+r.st+'">'+r.st+'</span>':'')+(withPlan&&r.stop!==null?'<div class="plan">進場 '+r.e_lo+'~'+r.e_hi+' · <span class="dn">停損 '+r.stop+'</span> · <span class="up">目標 '+r.t1+' / '+r.t2+'</span> · 風險 '+r.risk+'%</div>':'')+'</div><div style="text-align:right"><b>'+r.long+'</b> '+pc(r.ret1)+'<div class="mut">'+r.close+' '+esc(r.signal)+'</div></div></div>').join('')||'<div class="mut">目前沒有符合的個股</div>'}
function render(){
 const q=document.getElementById('q').value.trim().toLowerCase(),sg=document.getElementById('sig').value,mk=document.getElementById('mk').value,tg=document.getElementById('tg').value,ac=document.getElementById('act').value;
 let rows=DATA.filter(r=>(!q||(r.code+r.name).toLowerCase().includes(q))&&(!sg||r.signal===sg)&&(!mk||r.mkt===mk)&&(!tg||r.tags.includes(tg))&&(!ac||r.action===ac));
 rows.sort((a,b)=>{let x=a[sk],y=b[sk];if(sk==='plan'){x=a.e_hi;y=b.e_hi}if(Array.isArray(x)){x=x.length;y=y.length}if(x===null||x===undefined)x=-1e18;if(y===null||y===undefined)y=-1e18;return (x>y?1:x<y?-1:0)*sd});
 document.getElementById('hd').innerHTML=COLS.map(c=>'<th onclick="setSort(\''+c[0]+'\')">'+c[1]+(sk===c[0]?(sd<0?' ▼':' ▲'):'')+'</th>').join('');
 document.getElementById('bd').innerHTML=rows.map(r=>'<tr>'+COLS.map(c=>'<td>'+cell(r,c[0])+'</td>').join('')+'</tr>').join('')}
function setSort(k){if(sk===k)sd=-sd;else{sk=k;sd=(k==='code'||k==='name'||k==='mkt')?1:-1}render()}
let Q=null,QTXT='';
function twNow(){const d=new Date(Date.now()+8*36e5);return {day:d.getUTCDay(),min:d.getUTCHours()*60+d.getUTCMinutes()}}
function mktOpen(){const n=twNow();return n.day>=1&&n.day<=5&&n.min>=525&&n.min<=815}
function frac(){const n=twNow();if(!(n.day>=1&&n.day<=5))return 1;const m=n.min-540;if(m<=0||m>=270)return 1;return Math.max(m/270,0.08)}
function status(r){if(r.stop===null||r.stop===undefined)return '';const p=r.close;if(p<=r.stop)return '跌破停損';if(p>=r.t2)return '到達目標2';if(p>=r.t1)return '到達目標1';if(p>r.e_hi)return '高於進場區';if(p>=r.e_lo)return '進場區內';return '低於進場區'}
function applyQuotes(){DATA.forEach(r=>{if(!r._o)r._o={close:r.close,ret1:r.ret1,vr:r.vr};const x=Q?Q.q[r.code]:null;r.live=x||null;
 if(x){r.close=x.p;r.ret1=+((x.p/x.y-1)*100).toFixed(2);if(r.base&&x.v>0)r.vr=+((x.v*1000/frac())/r.base).toFixed(2)}
 r.st=status(r)})}
function renderAll(){applyQuotes();document.getElementById('meta').textContent=META.text+QTXT;
showTop('topL',[...DATA].sort((a,b)=>b.long-a.long||b.vr-a.vr).slice(0,10),true);
showTop('topS',DATA.filter(r=>r.tags.includes('潛伏吸籌')||r.tags.includes('法人連買')).sort((a,b)=>b.long-a.long).slice(0,10),false);
render()}
function init(){renderAll();refreshQ()}
function qurl(){const h=location.hostname,p=location.pathname.split('/').filter(Boolean);const gh=h.endsWith('.github.io');return 'https://raw.githubusercontent.com/'+(gh?h.split('.')[0]:'a525241613-bit')+'/'+((gh&&p[0])?p[0]:'tw-scanner')+'/quotes/quotes.json?t='+Date.now()}
async function refreshQ(){if(location.protocol==='file:')return;try{const r=await fetch(qurl());if(!r.ok)throw 0;const j=await r.json();Q=j;const age=(Date.now()-new Date(j.ts).getTime())/60000;
 const hm=j.ts.slice(11,19);QTXT=(mktOpen()&&age>3)?' · ⚠ 即時報價停在 '+hm+' (已 '+Math.round(age)+' 分鐘沒更新)':' · 即時報價 '+hm+' ('+j.n+' 檔)'+(mktOpen()?'':' (收盤價)')}
 catch(e){Q=null;QTXT=mktOpen()?' · 即時報價暫時取不到，目前為約 10 分鐘更新的資料':''}
 renderAll()}
setInterval(()=>{if(mktOpen()&&DATA.length)refreshQ()},15000);
if(DATA.length)init();
</script></body></html>"""


def write_html(rows, meta_text, path, refresh_sec=0):
    refresh = f'<meta http-equiv="refresh" content="{refresh_sec}">' if refresh_sec else ""
    data = json.dumps(rows, ensure_ascii=False).replace("</", "<\\/")
    meta = json.dumps({"text": meta_text}, ensure_ascii=False).replace("</", "<\\/")
    html = HTML.replace("__REFRESH__", refresh).replace("__DATA__", data).replace("__META__", meta)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(html)
    os.replace(tmp, path)


def print_console(rows):
    print("\n── 最優做多 Top 8 ──")
    for r in sorted(rows, key=lambda r: (-r["long"], -r["vr"]))[:8]:
        plan = f" 進場{r['e_lo']}~{r['e_hi']} 損{r['stop']} 目標{r['t1']}/{r['t2']}" if r["stop"] else ""
        print(f"  {r['code']} {r['name']:<8} {r['mkt']} 收{r['close']:>8} 漲跌{r['ret1']:>+6.2f}% 量比{r['vr']:>5.2f} "
              f"RSI{r['rsi']:>5.1f} 多分={r['long']:>3} {r['action']}{plan}")
    print()


# ---------------------------------------------------------------- 主流程
def run_once(args, open_browser):
    t0 = time.time()
    uni = build_universe(args)
    hist = fetch_all(uni)
    if not hist:
        log("[錯誤] 一檔 K 線都沒抓到 (網路或 Yahoo 暫時擋住)，請稍後再試")
        return False
    ref = max(hist.values(), key=len)
    dates = list(ref["date"].iloc[-8:])
    inst = load_inst(dates) if args.inst else {}
    rows = []
    for it in uni:
        df = hist.get(it["code"])
        if df is None:
            continue
        try:
            r = analyze(it, df, inst.get(it["code"]) if it["mkt"] == "上市" else None)
            if r:
                rows.append(r)
        except Exception as e:  # noqa: BLE001
            log(f"[警告] {it['code']} 分析失敗: {str(e)[:60]}")
    if not rows:
        log("[錯誤] 沒有可分析的個股")
        return False
    data_date = pd.Series([r["date"] for r in rows]).mode().iloc[0]
    now = datetime.now(TZ)
    state = "盤中" if (now.weekday() < 5 and 9 * 60 <= now.hour * 60 + now.minute < 13 * 60 + 30) else "盤後/休市"
    n_otc = sum(1 for r in rows if r["mkt"] == "上櫃")
    meta = (f"更新 {now:%Y-%m-%d %H:%M:%S} ({state}) · 資料日 {data_date} · 共 {len(rows)} 檔 "
            f"(上市 {len(rows) - n_otc} / 上櫃 {n_otc}) · 法人資料 {'有' if inst else '無'}")
    path = os.path.join(OUT_DIR, "tw_scan.html")
    write_html(rows, meta, path, refresh_sec=300 if args.loop else 0)
    print_console(rows)
    log(f"完成，用時 {time.time() - t0:.0f} 秒 → {path}")
    if open_browser:
        try:
            webbrowser.open("file:///" + path.replace("\\", "/"))
        except Exception:  # noqa: BLE001
            pass
    return True


def main():
    ap = argparse.ArgumentParser(description="台股強弱掃描器")
    ap.add_argument("--top", type=int, default=int(os.getenv("TOP_N", 150)), help="上市掃描成交值前幾名")
    ap.add_argument("--otc-top", type=int, default=int(os.getenv("OTC_TOP_N", 60)), help="上櫃掃描前幾名")
    ap.add_argument("--no-otc", dest="otc", action="store_false", help="不掃上櫃")
    ap.add_argument("--no-inst", dest="inst", action="store_false", help="不抓三大法人資料")
    ap.add_argument("--min-price", type=float, default=float(os.getenv("MIN_PRICE", 10)), help="最低股價")
    ap.add_argument("--min-value", type=float, default=float(os.getenv("MIN_VALUE_100M", 1)), help="最低成交值 (億元)")
    ap.add_argument("--loop", type=float, default=0, help="每幾分鐘自動更新一次 (0 = 只掃一次)")
    ap.add_argument("--no-open", action="store_true", help="不要自動開啟瀏覽器")
    args = ap.parse_args()

    first = True
    while True:
        try:
            run_once(args, open_browser=(first and not args.no_open))
            first = False
        except KeyboardInterrupt:
            raise
        except Exception as e:  # noqa: BLE001
            log(f"[錯誤] 本輪失敗: {e}")
        if not args.loop:
            break
        log(f"{args.loop:g} 分鐘後再更新 (Ctrl+C 結束)")
        try:
            time.sleep(args.loop * 60)
        except KeyboardInterrupt:
            break


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已結束")
        sys.exit(0)
