# -*- coding: utf-8 -*-
"""盤中即時報價：每 ~20 秒向證交所 MIS 取報價，寫到 quotes 分支的 quotes.json (網頁讀取)。
在 GitHub Actions 裡跑，約 08:50 啟動、13:35 結束。"""
import json, os, subprocess, sys, tempfile, time
from datetime import datetime, timezone, timedelta
import requests

TZ = timezone(timedelta(hours=8))
MIS = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
INTERVAL = float(os.getenv("QUOTE_INTERVAL", 20))
END_MIN = 13 * 60 + 35
S = requests.Session()
S.headers.update({"User-Agent": "Mozilla/5.0", "Referer": "https://mis.twse.com.tw/stock/index.jsp"})


def now():
    return datetime.now(TZ)


def init_session():
    try:
        S.get("https://mis.twse.com.tw/stock/index.jsp", timeout=15)
    except Exception as e:  # noqa: BLE001
        print("init session fail", str(e)[:80])


def load_codes(path="data.json"):
    with open(path, encoding="utf-8") as f:
        rows = json.load(f)["rows"]
    return [("otc_" if r["mkt"] == "上櫃" else "tse_") + r["code"] + ".tw" for r in rows]


def fnum(x):
    try:
        v = float(x)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def parse_item(m):
    code, y = m.get("c"), fnum(m.get("y"))
    if not code or not y:
        return None
    p, traded = fnum(m.get("z")), True
    if p is None:                                   # 還沒成交 / 試撮：用最佳買賣價中間值
        traded = False
        a = fnum((m.get("a") or "").split("_")[0])
        b = fnum((m.get("b") or "").split("_")[0])
        p = (a + b) / 2 if (a and b) else (a or b or y)
    try:
        v = int(float(m.get("v") or 0))
    except ValueError:
        v = 0
    return code, {"p": round(p, 2), "y": y, "o": fnum(m.get("o")), "h": fnum(m.get("h")), "l": fnum(m.get("l")),
                  "v": v, "t": m.get("t") or "", "tr": 1 if traded else 0}, m.get("d") or ""


def fetch(chs):
    out, maxd = {}, ""
    for i in range(0, len(chs), 60):
        part = chs[i:i + 60]
        try:
            r = S.get(MIS, params={"ex_ch": "|".join(part), "json": "1", "delay": "0",
                                   "_": int(time.time() * 1000)}, timeout=15)
            arr = r.json().get("msgArray", [])
        except Exception as e:  # noqa: BLE001
            print("batch fail:", str(e)[:80])
            init_session()
            continue
        for m in arr:
            it = parse_item(m)
            if it:
                out[it[0]] = it[1]
                maxd = max(maxd, it[2])
        time.sleep(0.4)
    return out, maxd


# ---- 推到 quotes 分支 (每次覆蓋同一個 commit，repo 不會變大，也不會觸發 Pages 重新部署)
QD = tempfile.mkdtemp()
_first = True


def sh(*a, check=True):
    return subprocess.run(a, cwd=QD, check=check, capture_output=True, text=True)


def setup_repo():
    repo, tok = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not repo or not tok:
        return False
    sh("git", "init", "-q")
    sh("git", "config", "user.name", "bot")
    sh("git", "config", "user.email", "bot@users.noreply.github.com")
    sh("git", "remote", "add", "origin", f"https://x-access-token:{tok}@github.com/{repo}.git")
    return True


def push(payload):
    global _first
    with open(os.path.join(QD, "quotes.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    sh("git", "add", "quotes.json")
    if _first:
        sh("git", "commit", "-q", "-m", "q")
        _first = False
    else:
        sh("git", "commit", "-q", "--amend", "-m", "q", "--allow-empty")
    r = sh("git", "push", "-q", "-f", "origin", "HEAD:refs/heads/quotes", check=False)
    if r.returncode:
        print("push fail:", r.stderr[-200:].replace(os.environ.get("GITHUB_TOKEN", "x"), "***"))


def refresh_codes():
    try:
        subprocess.run(["git", "fetch", "-q", "--depth", "1", "origin", "main"], check=True, capture_output=True)
        txt = subprocess.run(["git", "show", "origin/main:data.json"], check=True, capture_output=True, text=True).stdout
        rows = json.loads(txt)["rows"]
        return [("otc_" if r["mkt"] == "上櫃" else "tse_") + r["code"] + ".tw" for r in rows]
    except Exception:  # noqa: BLE001
        return None


def main():
    chs = load_codes()
    print(f"共 {len(chs)} 檔")
    init_session()
    have_repo = setup_repo()
    n = 0
    while True:
        t = now()
        mins = t.hour * 60 + t.minute
        if t.weekday() >= 5 or mins >= END_MIN:
            print("已收盤或休市，結束")
            return
        q, maxd = fetch(chs)
        if mins >= 9 * 60 + 20 and maxd and maxd != t.strftime("%Y%m%d"):
            print("今日無交易資料 (休市日)，結束")
            return
        if q:
            payload = {"ts": t.isoformat(timespec="seconds"), "date": maxd, "n": len(q), "q": q}
            if have_repo:
                push(payload)
            else:
                print("(本機測試) 取得", len(q), "檔")
            print(t.strftime("%H:%M:%S"), "更新", len(q), "檔")
        else:
            print(t.strftime("%H:%M:%S"), "這一輪沒有取到報價")
        n += 1
        if n % 30 == 0:
            new = refresh_codes()
            if new:
                chs = new
        time.sleep(INTERVAL if mins >= 9 * 60 - 5 else 60)


if __name__ == "__main__":
    main()
