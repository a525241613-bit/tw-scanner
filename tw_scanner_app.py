"""
台股強弱掃描器 — 網頁版 (Streamlit，操作方式比照加密貨幣掃描器)
================================================================
只做分析、不會下單。用瀏覽器開啟，可自動更新。

安裝 (一次就好):
    py -3.12 -m pip install streamlit plotly streamlit-autorefresh pandas numpy requests
執行:
    py -3.12 -m streamlit run tw_scanner_app.py --server.address 0.0.0.0 --server.port 8502
    電腦瀏覽器開 http://localhost:8502 ；手機 (同一個 Wi-Fi) 開 http://電腦內網IP:8502

資料: 證交所/櫃買公開資料挑選成交值前 N 名 + Yahoo 日K + 三大法人 (上市)。
!! 盤中資料 Yahoo 約延遲 10~20 分鐘；法人資料盤後才公布；評分是規則模型，不是預測，不是投資建議。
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
try:
    os.makedirs(CACHE_DIR, exist_ok=True)
except OSError:                      # 雲端主機的資料夾可能唯讀 → 改用系統暫存資料夾
    import tempfile
    OUT_DIR = os.path.join(tempfile.gettempdir(), "tw_scan_out")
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
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(res, f)
        except OSError:
            pass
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
    short_score = 100 - long_score

    uptrend = last > ma20.iloc[-1] and ma5.iloc[-1] > ma20.iloc[-1]
    downtrend = last < ma20.iloc[-1] and ma5.iloc[-1] < ma20.iloc[-1]
    if long_score >= 75 and uptrend and vr >= 1.0:
        signal = "強勢偏多"
    elif long_score >= 62:
        signal = "偏多"
    elif long_score <= 25 and downtrend:
        signal = "弱勢偏空"
    elif long_score <= 38:
        signal = "偏空"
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

    return {
        "code": item["code"], "name": item["name"], "mkt": item["mkt"],
        "close": round(last, 2), "ret1": round(ret1, 2), "ret5": round(ret5, 2), "ret20": round(ret20, 2),
        "vr": round(vr, 2), "rsi": round(rsi, 1),
        "inst5": round(net5 / 1000) if has_inst else None,
        "long": long_score, "short": short_score, "signal": signal, "tags": tags,
        "up": bool(uptrend), "dn": bool(downtrend),
        "date": str(df["date"].iloc[-1]),
    }




# ================================================================= Streamlit 介面
import streamlit as st
import plotly.express as px
import plotly.graph_objects as go
from plotly.subplots import make_subplots
from types import SimpleNamespace

st.set_page_config(page_title="台股強弱掃描器", page_icon="📈", layout="wide")

UP_COLOR, DN_COLOR = "#ff5a5f", "#2ecc71"        # 台股習慣：紅漲綠跌


def show_df(obj, **kw):
    """相容不同版本的 Streamlit (新版用 width='stretch'，舊版用 use_container_width)。"""
    try:
        st.dataframe(obj, width="stretch", **kw)
    except Exception:  # noqa: BLE001
        st.dataframe(obj, use_container_width=True, **kw)


def show_chart(fig):
    try:
        st.plotly_chart(fig, width="stretch")
    except Exception:  # noqa: BLE001
        st.plotly_chart(fig, use_container_width=True)


def parse_codes(text):
    seen, out = set(), []
    for c in re.findall(r"\d{4}", text or ""):
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


@st.cache_data(show_spinner=False, max_entries=4)
def scan(top_n, use_otc, otc_n, use_inst, min_price, min_value, extras, bucket, force):
    """bucket/force 只用來讓快取在「到了更新時間」或「按立即掃描」時失效。失敗時丟例外 (不會被快取)。"""
    args = SimpleNamespace(top=top_n, otc=use_otc, otc_top=otc_n, min_price=min_price, min_value=min_value)
    uni = build_universe(args)
    have = {it["code"] for it in uni}
    for code in extras:
        if code not in have:
            uni.append({"code": code, "name": NAME_MAP.get(code, code), "mkt": MKT_MAP.get(code, "上市"),
                        "close": float("nan"), "value": float("nan"), "extra": True})
    hist = fetch_all(uni)
    if not hist:
        raise RuntimeError("一檔 K 線都沒抓到 (網路或 Yahoo 暫時擋住)，請稍後再按「立即掃描」")
    ref = max(hist.values(), key=len)
    inst = load_inst(list(ref["date"].iloc[-8:])) if use_inst else {}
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
        raise RuntimeError("沒有可分析的個股")
    return {"rows": rows, "hist": hist, "inst_ok": bool(inst), "when": datetime.now(TZ),
            "requested": len(uni), "failed": len(uni) - len(rows)}


def red_green(v):
    try:
        return f"color:{UP_COLOR}" if v > 0 else (f"color:{DN_COLOR}" if v < 0 else "")
    except Exception:  # noqa: BLE001
        return ""


def stock_chart(code, name, df):
    d = df.tail(100).copy()
    d["date"] = pd.to_datetime(d["date"])
    for n in (5, 20, 60):
        d[f"ma{n}"] = df["close"].rolling(n).mean().tail(100).values
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.75, 0.25], vertical_spacing=0.03)
    fig.add_trace(go.Candlestick(x=d["date"], open=d["open"], high=d["high"], low=d["low"], close=d["close"],
                                 increasing_line_color=UP_COLOR, decreasing_line_color=DN_COLOR,
                                 increasing_fillcolor=UP_COLOR, decreasing_fillcolor=DN_COLOR, name="日K"), 1, 1)
    for n, col in ((5, "#f5c542"), (20, "#4aa3ff"), (60, "#b47cff")):
        fig.add_trace(go.Scatter(x=d["date"], y=d[f"ma{n}"], mode="lines", name=f"MA{n}",
                                 line=dict(width=1.3, color=col)), 1, 1)
    colors = [UP_COLOR if c >= o else DN_COLOR for o, c in zip(d["open"], d["close"])]
    fig.add_trace(go.Bar(x=d["date"], y=d["volume"] / 1000, marker_color=colors, name="成交量(張)"), 2, 1)
    fig.update_xaxes(rangebreaks=[dict(bounds=["sat", "mon"])], rangeslider_visible=False)
    fig.update_layout(height=520, margin=dict(l=10, r=10, t=40, b=10), title=f"{code} {name}", legend_orientation="h")
    return fig


# ----------------------------------------------------------------- 側欄
if "force" not in st.session_state:
    st.session_state.force = 0

with st.sidebar:
    st.header("掃描設定")
    top_n = st.selectbox("上市：成交值前幾名", [50, 100, 150, 200], index=2)
    use_otc = st.checkbox("包含上櫃", value=True)
    otc_n = st.selectbox("上櫃：成交值前幾名", [20, 40, 60, 100], index=2, disabled=not use_otc)
    use_inst = st.checkbox("使用三大法人買賣超 (上市)", value=True)
    refresh = st.select_slider("自動更新秒數", options=[60, 120, 300, 600], value=300)
    min_price = st.number_input("最低股價", min_value=1.0, max_value=1000.0, value=10.0, step=1.0)
    min_value = st.number_input("最低成交值 (億元)", min_value=0.0, max_value=100.0, value=1.0, step=0.5)
    extra_text = st.text_area("額外加入代號 (逗號或空白分隔)", value="", placeholder="例如 2330, 3008, 6488")
    st.divider()
    long_th = st.slider("偏多分數門檻", 55, 95, 70)
    short_th = st.slider("偏空分數門檻", 55, 95, 70)
    min_vr = st.slider("最低量比", 0.5, 3.0, 1.0, 0.05)
    st.caption("偏多訊號 = 多分達標 + 量比達標 + 收盤在月線上且 5MA>20MA；偏空訊號則相反。")

# 自動刷新 (放在前面，這樣即使掃描失敗也會自動重試)
try:
    from streamlit_autorefresh import st_autorefresh
    st_autorefresh(interval=int(refresh) * 1000, key="tw_refresh")
    auto_ok = True
except Exception:  # noqa: BLE001
    auto_ok = False

# ----------------------------------------------------------------- 主畫面
st.title("📈 台股強弱掃描器")
now = datetime.now(TZ)
is_open = now.weekday() < 5 and 9 * 60 <= now.hour * 60 + now.minute < 13 * 60 + 30
st.caption("證交所/櫃買公開資料 + Yahoo 日K｜多空強弱分、量比、RSI、三大法人籌碼｜只做分析，不會下單")

a1, a2, a3, a4 = st.columns(4)
a1.metric("市場", "上市 + 上櫃" if use_otc else "上市")
a2.metric("掃描範圍", f"上市 {top_n}" + (f" + 上櫃 {otc_n}" if use_otc else ""))
a3.metric("盤勢狀態", "盤中" if is_open else "盤後/休市")
a4.metric("刷新間隔", f"{refresh} 秒")

if st.button("🔄 立即掃描", type="primary"):
    st.session_state.force += 1
if not auto_ok:
    st.caption("自動刷新元件未安裝 (py -3.12 -m pip install streamlit-autorefresh)；目前請手動按「立即掃描」。")

try:
    with st.spinner("正在抓取清單、K 線與三大法人資料… (第一次約 1~2 分鐘，之後會快很多)"):
        res = scan(int(top_n), bool(use_otc), int(otc_n), bool(use_inst), float(min_price), float(min_value),
                   tuple(parse_codes(extra_text)), int(time.time() // int(refresh)), int(st.session_state.force))
except Exception as e:  # noqa: BLE001
    st.error(f"掃描失敗：{e}")
    st.stop()

df = pd.DataFrame(res["rows"])
df["score"] = df[["long", "short"]].max(axis=1)
df["方向"] = np.where(df["long"] >= df["short"], "偏多", "偏空")
df["訊號"] = "觀望"
ok_vr = df["vr"] >= min_vr
df.loc[(df["long"] >= long_th) & ok_vr & df["up"], "訊號"] = "偏多訊號"
df.loc[(df["short"] >= short_th) & ok_vr & df["dn"], "訊號"] = "偏空訊號"

long_n, short_n = int((df["訊號"] == "偏多訊號").sum()), int((df["訊號"] == "偏空訊號").sum())
b1, b2, b3, b4 = st.columns(4)
b1.metric("有效掃描檔數", len(df))
b2.metric("偏多訊號", long_n)
b3.metric("偏空訊號", short_n)
b4.metric("觀望", len(df) - long_n - short_n)
data_date = pd.Series(df["date"]).mode().iloc[0]
st.caption(f"最後掃描：{res['when']:%Y-%m-%d %H:%M:%S}｜資料日：{data_date}｜"
           f"三大法人：{'已納入' if res['inst_ok'] else '無資料 (分數已改用其他項目換算)'}｜"
           f"{'盤中 Yahoo 約延遲 10~20 分鐘，量比已換算成全日量' if is_open else '盤後資料'}"
           + (f"｜{res['failed']} 檔抓取失敗已略過" if res["failed"] else ""))

# ---- 排行榜
st.subheader("市場強弱排行榜")
flt = st.radio("篩選", ["全部", "偏多訊號", "偏空訊號", "潛伏吸籌", "法人連買", "爆量突破"], horizontal=True)
view = df.copy()
view["標籤"] = view["tags"].map(lambda t: "、".join(t))
if flt in ("偏多訊號", "偏空訊號"):
    view = view[view["訊號"] == flt]
elif flt != "全部":
    key = "突破" if flt == "爆量突破" else flt
    view = view[view["標籤"].str.contains(key)]
view = view.sort_values(["score", "vr"], ascending=False)
view["評分"] = view.apply(lambda r: f"{r['long']} 多 / {r['short']} 空", axis=1)
view = view.rename(columns={"code": "代號", "name": "名稱", "mkt": "市場", "close": "收盤", "ret1": "漲跌%",
                            "ret5": "5日%", "ret20": "20日%", "vr": "量比", "rsi": "RSI", "inst5": "法人5日(張)"})
cols = ["代號", "名稱", "市場", "收盤", "漲跌%", "5日%", "20日%", "量比", "RSI", "法人5日(張)", "評分", "訊號", "標籤"]
if view.empty:
    st.info("目前沒有符合這個篩選的個股。")
else:
    try:
        sty = (view[cols].style.map(red_green, subset=["漲跌%", "5日%", "20日%", "法人5日(張)"])
               .format({"收盤": "{:.2f}", "漲跌%": "{:+.2f}%", "5日%": "{:+.2f}%", "20日%": "{:+.2f}%",
                        "量比": "{:.2f}x", "RSI": "{:.1f}", "法人5日(張)": "{:,.0f}"}, na_rep="—"))
        show_df(sty, hide_index=True, height=460)
    except Exception:  # noqa: BLE001
        show_df(view[cols], hide_index=True, height=460)

# ---- 分數分布
st.subheader("強弱分數分布")
chart = df.nlargest(20, "score").sort_values("score").copy()
chart["個股"] = chart["code"] + " " + chart["name"]
fig = px.bar(chart, x="score", y="個股", color="方向", orientation="h", range_x=[0, 100],
             color_discrete_map={"偏多": UP_COLOR, "偏空": DN_COLOR}, title="Top 20 強弱分數 (紅=偏多、綠=偏空)")
fig.update_layout(height=560, margin=dict(l=10, r=10, t=40, b=10))
show_chart(fig)

# ---- 個股
st.subheader("個股分析")
labels = {r["code"]: f"{r['code']} {r['name']}" for _, r in df.sort_values("score", ascending=False).iterrows()}
pick = st.selectbox("選擇個股", list(labels.keys()), format_func=lambda c: labels[c])
row = df[df["code"] == pick].iloc[0]
c1, c2, c3, c4, c5 = st.columns(5)
c1.metric("收盤", f"{row['close']:.2f}", f"{row['ret1']:+.2f}%", delta_color="inverse")
c2.metric("多方分數", int(row["long"]))
c3.metric("空方分數", int(row["short"]))
c4.metric("量比", f"{row['vr']:.2f}x")
c5.metric("RSI(14)", f"{row['rsi']:.1f}")
inst_txt = "—(上櫃或無資料)" if pd.isna(row["inst5"]) else f"{int(row['inst5']):+,} 張"
st.write(f"**目前判斷：** {row['訊號']}（強度：{row['signal']}）　｜　5日 {row['ret5']:+.2f}%　20日 {row['ret20']:+.2f}%"
         f"　｜　法人近5日：{inst_txt}　｜　標籤：{'、'.join(row['tags']) if row['tags'] else '無'}")
show_chart(stock_chart(pick, row["name"], res["hist"][pick]))

st.divider()
st.caption("風險提醒：評分是規則模型，不是預測，也沒有回測；法人資料只有上市個股且盤後才公布。台股融券/借券限制多，"
           "偏空訊號更適合當作避開或減碼的參考。這不是投資建議，本程式也不會下單。")
