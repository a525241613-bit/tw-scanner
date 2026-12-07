# -*- coding: utf-8 -*-
"""補充資料（全部 fail-soft，取不到就略過）：大盤(0050)多空環境、處置/注意股、除權息、產業別、月營收年增。
由 update_data.py 呼叫，結果寫進 data.json 的 "ctx"，網頁直接讀，不需要瀏覽器連外。"""
import re
from datetime import datetime, timedelta

B = "https://openapi.twse.com.tw/v1/"
INDN = {"01": "水泥", "02": "食品", "03": "塑膠", "04": "紡織", "05": "電機機械", "06": "電器電纜", "08": "玻璃陶瓷",
        "09": "造紙", "10": "鋼鐵", "11": "橡膠", "12": "汽車", "14": "建材營造", "15": "航運", "16": "觀光餐旅",
        "17": "金融保險", "18": "貿易百貨", "20": "其他", "21": "化學", "22": "生技醫療", "23": "油電燃氣",
        "24": "半導體", "25": "電腦及週邊", "26": "光電", "27": "通信網路", "28": "電子零組件", "29": "電子通路",
        "30": "資訊服務", "31": "其他電子", "35": "綠能環保", "36": "數位雲端", "37": "運動休閒", "38": "居家生活"}


def kf(o, pat):
    for k, v in o.items():
        if re.search(pat, k, re.I):
            return v
    return None


def code_of(o):
    return str(kf(o, r"^(Code|證券代號|公司代號|股票代號)") or "").strip()


def roc_iso(x):
    x = str(x or "").strip()
    if re.fullmatch(r"\d{7}", x):
        return f"{int(x[:3]) + 1911}-{x[3:5]}-{x[5:7]}"
    if re.fullmatch(r"\d{8}", x):
        return f"{x[:4]}-{x[4:6]}-{x[6:8]}"
    m = re.search(r"(\d{2,4})\D+(\d{1,2})\D+(\d{1,2})", x)
    if not m:
        return ""
    y = int(m.group(1))
    if y < 1911:
        y += 1911
    return f"{y}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"


def regime(get):
    """0050 日K（Yahoo）→ 多頭/空頭/盤整。"""
    j = get("https://query1.finance.yahoo.com/v8/finance/chart/0050.TW", {"range": "2y", "interval": "1d"})
    q = j["chart"]["result"][0]["indicators"]["quote"][0]["close"]
    c = [x for x in q if x]
    if len(c) < 70:
        return None
    avg = lambda n: sum(c[-n:]) / n if len(c) >= n else None
    p, m20, m60, m240 = c[-1], avg(20), avg(60), avg(240)
    k, lab = "range", "盤整"
    if p > m60 and m20 > m60 and (m240 is None or p > m240):
        k, lab = "bull", "多頭"
    elif p < m60 and m20 < m60:
        k, lab = "bear", "空頭"
    r = lambda v: None if v is None else round(v, 2)
    return {"k": k, "lab": lab, "p": r(p), "m20": r(m20), "m60": r(m60), "m240": r(m240),
            "chg5": round((c[-1] / c[-6] - 1) * 100, 2)}


def fetch_extras(get, now=None):
    now = now or datetime.now()
    today = now.strftime("%Y-%m-%d")
    lim = (now + timedelta(days=7)).strftime("%Y-%m-%d")

    def sf(path):
        try:
            j = get(B + path, retries=2)
            return j if isinstance(j, list) and j else None
        except Exception as e:  # noqa: BLE001
            print("extras 取不到", path, str(e)[:60])
            return None

    rv, dp, nt, xd, ind = (sf("opendata/t187ap05_L"), sf("announcement/punish"), sf("announcement/notice"),
                           sf("exchangeReport/TWT48U_ALL"), sf("opendata/t187ap03_L"))
    ctx = {"rev": {}, "dispo": [], "notice": [], "exd": {}, "ind": {}, "regime": None,
           "avail": {"rev": bool(rv), "dispo": bool(dp), "notice": bool(nt), "exd": bool(xd), "ind": bool(ind)}}
    for o in rv or []:
        try:
            y = float(str(kf(o, r"去年同月增減")).replace(",", ""))
        except (TypeError, ValueError):
            continue
        c = code_of(o)
        if c:
            ctx["rev"][c] = y
    for o in dp or []:
        c = code_of(o)
        if not c:
            continue
        per = str(kf(o, r"期間|Period|起迄") or "")
        ds = [roc_iso(m) for m in re.findall(r"\d{2,4}[/.年-]\d{1,2}[/.月-]\d{1,2}", per)]
        ds = [d for d in ds if d]
        if len(ds) >= 2 and ds[-1] < today:      # 處置期間已結束
            continue
        ctx["dispo"].append(c)
    for o in nt or []:
        c = code_of(o)
        if c:
            ctx["notice"].append(c)
    for o in xd or []:
        c, d = code_of(o), roc_iso(kf(o, r"(Date|日期)"))
        if c and d and today <= d <= lim:
            ctx["exd"][c] = d
    for o in ind or []:
        c, v = code_of(o), str(kf(o, r"產業別|Industry") or "").strip()
        if c and v:
            ctx["ind"][c] = INDN.get(v) or INDN.get(v.zfill(2)) or v
    try:
        ctx["regime"] = regime(get)
    except Exception as e:  # noqa: BLE001
        print("大盤環境取不到", str(e)[:60])
    return ctx
