# -*- coding: utf-8 -*-
"""GitHub Actions 用：抓資料 -> 計算分數 -> 寫成 data.json (網頁讀這個檔)"""
import json, os, sys, types
from datetime import datetime
import pandas as pd
import tw_stock_scanner as t

args = types.SimpleNamespace(
    top=int(os.getenv("TOP_N", 150)), otc_top=int(os.getenv("OTC_TOP_N", 60)),
    otc=True, inst=True,
    min_price=float(os.getenv("MIN_PRICE", 10)), min_value=float(os.getenv("MIN_VALUE_100M", 1)),
)
uni = t.build_universe(args)
hist = t.fetch_all(uni)
if not hist:
    print("沒抓到任何 K 線，保留舊 data.json"); sys.exit(0)
ref = max(hist.values(), key=len)
dates = list(ref["date"].iloc[-8:])
inst = t.load_inst(dates) if args.inst else {}
rows = []
for it in uni:
    df = hist.get(it["code"])
    if df is None:
        continue
    try:
        r = t.analyze(it, df, inst.get(it["code"]) if it["mkt"] == "上市" else None)
        if r:
            rows.append(r)
    except Exception as e:
        print("分析失敗", it["code"], str(e)[:60])
if len(rows) < 20:
    print("可分析檔數太少，保留舊 data.json"); sys.exit(0)
data_date = pd.Series([r["date"] for r in rows]).mode().iloc[0]
now = datetime.now(t.TZ)
state = "盤中" if (now.weekday() < 5 and 9*60 <= now.hour*60+now.minute < 13*60+30) else "盤後/休市"
n_otc = sum(1 for r in rows if r["mkt"] == "上櫃")
meta = (f"更新 {now:%Y-%m-%d %H:%M} ({state}) · 資料日 {data_date} · 共 {len(rows)} 檔 "
        f"(上市 {len(rows)-n_otc} / 上櫃 {n_otc}) · 法人資料 {'有' if inst else '無'}")
ctx = {}
try:
    import tw_extras
    ctx = tw_extras.fetch_extras(t.http_get_json)
    print("extras:", ctx.get("avail"), "regime:", (ctx.get("regime") or {}).get("lab"))
except Exception as e:
    print("extras 失敗(略過):", str(e)[:80])
with open("data.json", "w", encoding="utf-8") as f:
    json.dump({"meta": meta, "rows": rows, "ctx": ctx}, f, ensure_ascii=False)
print("OK", meta)
