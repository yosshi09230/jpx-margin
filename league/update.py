# -*- coding: utf-8 -*-
"""リターン大会の価格更新。
  python league/update.py OUT.json          1回だけ更新
  python league/update.py OUT.json --is-open 市場が開いていれば終了コード0
OUT.json が既にあれば前回値として読み、取得に失敗した銘柄は前回値を使う（staleを付ける）。
"""
import datetime as dt
import json
import os
import sys
from zoneinfo import ZoneInfo

NY, JST, UTC = ZoneInfo("America/New_York"), ZoneInfo("Asia/Tokyo"), dt.timezone.utc
HERE = os.path.dirname(os.path.abspath(__file__))


def market_open(now):
    """更新を続ける時間帯: 日曜14:00 UTC（東京の月曜の寄り付き10時間前）〜金曜21:30 UTC（米国の引け後）。
    平日は途切れさせず、週末だけ休む。日曜はGitHubの定時実行のどれか1回が届けば再開する"""
    t = now.astimezone(UTC)
    m = t.hour * 60 + t.minute
    return {4: m <= 1290, 5: False, 6: m >= 840}.get(t.weekday(), True)


def trading(now):
    """米国か東京の取引時間中（配信の遅れの分だけ後ろに余裕を持つ）。この間は更新間隔を短くする"""
    us, jp = now.astimezone(NY), now.astimezone(JST)
    m = lambda t: t.hour * 60 + t.minute
    return (us.weekday() < 5 and 570 <= m(us) <= 985) or (jp.weekday() < 5 and 540 <= m(jp) <= 960)


def daily(symbols, start):
    """{symbol: {date: (open, close)}} 株式分割は調整済み・配当は未調整"""
    import yfinance as yf
    out = {}
    begin = (dt.date.fromisoformat(start) - dt.timedelta(days=5)).isoformat()
    for s in symbols:
        try:
            tk = yf.Ticker(s)
            df = tk.history(start=begin, interval="1d", auto_adjust=False)
            meta = tk.history_metadata or {}
            df = df.dropna(subset=["Open"])   # 終値だけ未配信の日があるため、終値の欠けは下で補う
            out[s] = {i.strftime("%Y-%m-%d"): (float(r.Open), float(r.Close)) for i, r in df.iterrows()}
            # 最新の日足には時間外の価格が入ることがあるため、通常取引の価格に置き換える
            rp, rt = meta.get("regularMarketPrice"), meta.get("regularMarketTime")
            if rp and rt and out[s] and s not in ("BTC-USD", "JPY=X"):
                ts = rt.timestamp() if hasattr(rt, "timestamp") else float(rt)
                day = dt.datetime.fromtimestamp(ts, JST if s.endswith(".T") else NY).strftime("%Y-%m-%d")
                if day in out[s] and abs(rp / out[s][day][0] - 1) < 0.9:
                    print(s, day, "日足", out[s][day], "通常取引", rp)
                    out[s][day] = (out[s][day][0], float(rp))
            out[s] = {d: v for d, v in out[s].items() if v[1] == v[1]}   # 終値が欠けたままの日は除く
        except Exception as e:
            print("取得失敗", s, e)
            out[s] = {}
    return out


def intraday_open(symbol, when):
    """when 以降で最初の5分足の始値"""
    import yfinance as yf
    try:
        df = yf.Ticker(symbol).history(start=when.date() - dt.timedelta(days=1), end=when.date() + dt.timedelta(days=2),
                                       interval="5m").dropna(subset=["Open"])
        df = df[df.index >= when]
        if len(df) and (df.index[0] - when) < dt.timedelta(hours=1):
            return float(df.Open.iloc[0])
    except Exception as e:
        print("5分足の取得失敗", symbol, e)


def coinbase(path):
    import requests
    r = requests.get(path, timeout=20, headers={"User-Agent": "league"})
    r.raise_for_status()
    return r.json()


def btc_base(when):
    try:
        z = lambda t: t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = coinbase("https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=60&start=%s&end=%s"
                        % (z(when), z(when + dt.timedelta(minutes=5))))
        hit = [c for c in rows if c[0] == int(when.timestamp())]   # [time, low, high, open, close, vol]
        if hit:
            return float(hit[0][3])
    except Exception as e:
        print("BTC開始価格の取得失敗", e)
    return intraday_open("BTC-USD", when)


def btc_now():
    try:
        return float(coinbase("https://api.coinbase.com/v2/prices/BTC-USD/spot")["data"]["amount"])
    except Exception as e:
        print("BTC現在値の取得失敗", e)


def last(series, day):
    ks = [d for d in series if d <= day]
    return series[max(ks)][1] if ks else None


def compute(cfg, prev, now, px, btc_b, btc_n, fx_b):
    """px: daily() の結果（BTC-USD と JPY=X を含む）"""
    ended = now.astimezone(NY).date().isoformat() > cfg["end"]
    asof = min(now.astimezone(NY).date().isoformat(), cfg["end"])
    asof_jp = min(now.astimezone(JST).date().isoformat(), cfg["end"])
    old = prev.get("assets", {})
    fx_now = last(px.get("JPY=X", {}), asof_jp) or prev.get("fx")
    fx_b = fx_b or prev.get("fx_base")
    assets = {}
    for s in sorted({p for pl in cfg["players"] for p in pl["picks"]}):
        o = old.get(s, {})
        jp = s.endswith(".T")
        a = {"name": cfg["names"].get(s, s), "cur": "JPY" if jp else "USD", "stale": False}
        if s == "BTC":
            base, now_p = btc_b or o.get("base"), (last(px.get("BTC-USD", {}), asof) if ended else btc_n)
        else:
            d = px.get(s, {})
            start = cfg["jp_start" if jp else "us_start"]
            base = d[start][0] if start in d else o.get("base")
            now_p = last({k: v for k, v in d.items() if k >= start}, asof_jp if jp else asof)
        if base and not now_p:
            now_p, a["stale"] = o.get("price") or base, True
        if jp and not (fx_b and fx_now):
            base = None
        a["base"], a["price"] = base, (now_p if base else None)
        if base:
            a["base_usd"] = base / fx_b if jp else base
            a["price_usd"] = now_p / fx_now if jp else now_p
            a["ret"] = a["price_usd"] / a["base_usd"] - 1
        assets[s] = a

    def usd_close(s, day):
        jp = s.endswith(".T")
        if day < cfg["jp_start" if jp else "us_start"]:
            return None
        v = last(px.get("BTC-USD" if s == "BTC" else s, {}), day)
        if v and jp:
            f = last(px.get("JPY=X", {}), day)
            return v / f if f else None
        return v

    days = sorted({d for s, ser in px.items() if s not in ("BTC-USD", "JPY=X") and not s.endswith(".T")
                   for d in ser if cfg["us_start"] <= d < asof})
    if ended:
        days = [d for d in days if d < cfg["end"]]
    players, cap = [], cfg["capital_usd"]
    hist = [{"d": "start", "v": {}}] + [{"d": d, "v": {}} for d in days] + [{"d": asof, "v": {}}]
    for pl in cfg["players"]:
        picks = pl["picks"]
        rec = {"name": pl["name"], "holdings": []}
        if picks:
            alloc = cap / len(picks)
            for s in picks:
                a = assets[s]
                v = alloc * (1 + a["ret"]) if a["base"] else alloc
                rec["holdings"].append({"s": s, "alloc": alloc, "value": v})
            rec["value"] = sum(h["value"] for h in rec["holdings"])
            rec["ret"] = rec["value"] / cap - 1
            hist[0]["v"][pl["name"]] = 0
            for h in hist[1:-1]:
                t = 0
                for s in picks:
                    c = usd_close(s, h["d"]) if assets[s]["base"] else None
                    t += alloc * (c / assets[s]["base_usd"] if c else 1)
                h["v"][pl["name"]] = t / cap - 1
            hist[-1]["v"][pl["name"]] = rec["ret"]
        players.append(rec)
    return {"title": cfg["title"], "capital": cap, "us_start": cfg["us_start"], "jp_start": cfg["jp_start"],
            "end": cfg["end"], "ended": ended, "updated": now.astimezone(UTC).isoformat(timespec="seconds"),
            "fx": fx_now, "fx_base": fx_b, "assets": assets, "players": players, "history": hist}


def bars5m(symbols, begin):
    """{symbol: [(5分足の終わりの時刻epoch, 終値), ...]}"""
    import yfinance as yf
    out = {}
    for s in symbols:
        try:
            df = yf.Ticker(s).history(start=begin.date() - dt.timedelta(days=12), interval="5m", auto_adjust=False)   # 週末・連休でも直前の終値を含める
            df = df.dropna(subset=["Close"])
            out[s] = [(int(i.timestamp()) + 300, float(c)) for i, c in df.Close.items()]
        except Exception as e:
            print("5分足の取得失敗", s, e)
    return out


def backfill(cfg, data, bars, t0, t1, step=600):
    """t0〜t1 を step 秒ごとに再計算して [[epoch, [参加者順のリターン]], ...] を返す"""
    import bisect
    A, start = data["assets"], {}
    for s in A:
        d, tz, h, m = (cfg["jp_start"], JST, 9, 0) if s.endswith(".T") else (cfg["us_start"], NY, 9, 30)
        start[s] = dt.datetime.combine(dt.date.fromisoformat(d), dt.time(h, m), tz).timestamp()
    times = {k: [b[0] for b in v] for k, v in bars.items()}

    def at(key, t):
        i = bisect.bisect_right(times.get(key, []), t) - 1
        return bars[key][i] if i >= 0 else None

    def growth(s, t):
        b = at("BTC-USD" if s == "BTC" else s, t)
        if not A[s]["base"] or t <= start[s]:
            return 1.0   # まだ買っていない
        if not b:
            return 1 + A[s]["ret"]   # 値動きが取れないときは0%に戻さず、最新の値を使う
        if b[0] <= start[s]:
            return 1.0
        if s != "BTC" and b == bars[s][-1] and t - b[0] >= 1200:
            return 1 + A[s]["ret"]   # 引け後。5分足の最後は引けの価格とずれるので、正式な終値を使う
        px = b[1]
        if s.endswith(".T"):
            f = at("JPY=X", t)
            px /= f[1] if f else data["fx"]
        return px / A[s]["base_usd"]

    return [[t, [round(sum(growth(s, t) for s in p["picks"]) / len(p["picks"]) - 1, 6) if p["picks"] else None
                 for p in cfg["players"]]] for t in range(int(t0), int(t1), step)]


def add_intraday(cfg, prev, data, now, get_bars=bars5m):
    """直近8日分の10分ごとの推移。銘柄や開始価格が変わったとき・取得が途切れたときは5分足から補う"""
    sig = json.dumps([3, [[p["name"], p["picks"]] for p in cfg["players"]],
                      {s: round(a["base"], 2) for s, a in data["assets"].items() if a["base"]}], ensure_ascii=False)
    begin = dt.datetime.combine(dt.date.fromisoformat(cfg["us_start"]), dt.time(9, 30), NY).timestamp()
    t = int(now.timestamp())
    old = prev.get("intraday", []) if prev.get("intraday_sig") == sig else []
    keep = t - 8 * 86400
    old = [x for x in old if x[0] >= keep]
    if not data["ended"]:
        t0 = old[-1][0] + 600 if old else max(begin, keep)
        if t - t0 > 1200:
            syms = ["BTC-USD" if s == "BTC" else s for s in data["assets"]] + ["JPY=X"]
            bars = get_bars(syms, dt.datetime.fromtimestamp(t0, UTC))
            if len(bars) == len(syms):
                old += backfill(cfg, data, bars, t0, t - 300)
            else:
                sig = ""   # 一部の銘柄が取れなかったので、次回あらためて全体を作り直す
        if len(old) > 1 and t - old[-2][0] < 570:
            old.pop()   # 最後の点は最新値。約10分たつまでは置き換えて、点が増えすぎないようにする
        if t >= begin:
            old.append([t, [round(p["ret"], 6) if "ret" in p else None for p in data["players"]]])
    data["intraday"], data["intraday_sig"] = old, sig


def main():
    now = dt.datetime.now(UTC)
    if "--is-open" in sys.argv:
        return 0 if market_open(now) else 1
    if "--is-trading" in sys.argv:
        return 0 if trading(now) else 1
    out = sys.argv[1]
    cfg = json.load(open(os.path.join(HERE, "players.json"), encoding="utf-8"))
    prev = json.load(open(out, encoding="utf-8")) if os.path.exists(out) else {}
    if (prev.get("us_start"), prev.get("jp_start")) != (cfg["us_start"], cfg["jp_start"]):
        prev = {}
    symbols = sorted({p for pl in cfg["players"] for p in pl["picks"] if p != "BTC"}) + ["BTC-USD", "JPY=X"]
    px = daily(symbols, cfg["us_start"])
    at = lambda day, h, m, tz: dt.datetime.combine(dt.date.fromisoformat(day), dt.time(h, m), tz)
    t_us, t_jp = at(cfg["us_start"], 9, 30, NY), at(cfg["jp_start"], 9, 0, JST)
    btc_b = prev.get("assets", {}).get("BTC", {}).get("base") or (btc_base(t_us) if now > t_us else None)
    fx_b = prev.get("fx_base") or (intraday_open("JPY=X", t_jp) if now > t_jp else None)
    data = compute(cfg, prev, now, px, btc_b, btc_now(), fx_b)
    add_intraday(cfg, prev, data, now)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    print("推移の点数", len(data["intraday"]))
    for s, a in data["assets"].items():
        print(s, a["base"], a["price"], a.get("ret"), "STALE" if a["stale"] else "")
    for p in data["players"]:
        print(p["name"], p.get("value"), p.get("ret"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
