"""Независимая сверка №36-Б (шорт через сутки после листинга на Upbit). Свой разбор заголовков,
часовые свечи вместо минутных, контроль — похожие по обороту перпы в те же дни.

  export DATA_ROOT="/Users/mac/bot ctypto/data"
  .venv/bin/python -m scripts.verify_upbit_listing

Из основного скрипта берутся только готовые сделки — для сравнения одна к одной.
"""
from __future__ import annotations

import json
import re

import numpy as np
import pandas as pd

from scripts.binance_metrics_fetch import root as bm_root
from scripts.measure_trend_basket import symbols
from scripts.verify_funding_basket import read_daily, read_events

RES = bm_root().parent
COST = 2 * (0.00055 + 0.0010)
DAY = pd.Timedelta(days=1)


def notices() -> list[tuple[pd.Timestamp, str]]:
    """(время UTC, монета): заголовок режется по скобкам, без выражений основного расчёта."""
    out = []
    p = RES / "events_probe" / "probe_data" / "upbit_trade_notices.json"
    for a in json.loads(p.read_text()):
        t = a["title"]
        if "KRW" not in t or not ("신규 거래지원" in t or "디지털 자산 추가" in t):
            continue
        ts = pd.Timestamp(a["first_listed_at"]).tz_convert("UTC").tz_localize(None)
        cells = re.findall(r"\(([^()]*)\)", t)
        for k, c in enumerate(cells):
            nxt = cells[k + 1] if k + 1 < len(cells) else ""
            own = re.search(re.escape(f"({c})({nxt})"), t) and "마켓" in nxt
            if own and "KRW" not in nxt:
                continue
            for w in (x.strip() for x in c.split(",")):
                if re.fullmatch(r"[A-Z0-9]{1,12}", w) and w not in ("KRW", "BTC", "USDT"):
                    out.append((ts, w))
    return sorted(set(out))


def candles(s: str, t0: pd.Timestamp, t1: pd.Timestamp) -> pd.DataFrame:
    rows = []
    for ym in pd.period_range(t0, t1, freq="M").strftime("%Y-%m"):
        f = bm_root() / "klines" / s / f"{s}-1h-{ym}.csv"
        if f.exists():
            for ln in f.read_text().splitlines():
                v = ln.split(",")
                if v[0].isdigit() and float(v[5]) > 0:
                    rows.append((int(v[0]), *map(float, v[1:5])))
    d = pd.DataFrame(rows, columns=["t", "o", "h", "l", "c"]).drop_duplicates("t").sort_values("t")
    d.index = pd.to_datetime(d["t"], unit="ms")
    return d


def short(px: pd.DataFrame, ev: pd.Series, t: pd.Timestamp, days: int, stop: float) -> float:
    """Шорт с часа t: стоп по максимуму часа, исполнение на 1% хуже."""
    t = t.ceil("h")
    w = px[(px.index >= t) & (px.index <= t + days * DAY)]
    if len(w) < 20 or w.index[0] - t > pd.Timedelta(hours=2) or \
            t + days * DAY - w.index[-1] > pd.Timedelta(hours=2):
        return np.nan
    e = w["o"].iloc[0]
    lvl, body = e * (1 + stop), w.iloc[:-1]
    hit = np.flatnonzero(body["h"].to_numpy() >= lvl)
    if len(hit):
        out, end = max(body["o"].iloc[hit[0]], lvl) * 1.01, body.index[hit[0]]
    else:
        out, end = w["o"].iloc[-1], w.index[-1]
    f = ev[(ev.index > t) & (ev.index <= end)]
    paid = sum(r * w["c"].asof(k) / e for k, r in f.items())
    return 1 - out / e + paid - COST


def ci(v: pd.Series, day: pd.Series, q: float = 2.5) -> str:
    g = [x.to_numpy() for _, x in v.dropna().groupby(day)]
    rng = np.random.default_rng(1)
    b = [np.concatenate([g[i] for i in rng.integers(0, len(g), len(g))]).mean()
         for _ in range(2000)]
    return f"n {v.notna().sum()}, {v.mean():+.2%} [{np.percentile(b, q):+.2%}; " \
           f"{np.percentile(b, 100 - q):+.2%}], медиана {v.median():+.2%}"


def main() -> None:
    have = {s: read_daily(s) for s in symbols()}
    have = {s: d for s, d in have.items() if d is not None}
    rows = []
    for ts, w in notices():
        s = next((x for x in (f"{w}USDT", f"1000{w}USDT", f"1000000{w}USDT", f"1M{w}USDT")
                  if x in have), None)
        if s is None:
            continue
        d, day = have[s], ts.normalize()
        if day in d.index and day - DAY in d.index and (d.index < day).sum() >= 7:
            rows.append(dict(ts=ts, day=day, token=w, sym=s, age=int((d.index < day).sum()),
                             qv=d["qv"][day - DAY]))
    e = pd.DataFrame(rows)
    main_t = pd.read_pickle(RES / "delist" / "trades_upbit_b.pkl")
    main_t["ts"] = main_t["t0"].dt.tz_localize(None)
    print(f"событий {len(e)}; в основном расчёте сделок {len(main_t)}")
    fund = {s: read_events(s) for s in e["sym"].unique()}
    px = {k: candles(r.sym, r.ts, r.ts + 40 * DAY) for k, r in e.iterrows()}
    e["net"] = [short(px[k], fund[r.sym], r.ts + DAY, 7, 0.30) for k, r in e.iterrows()]
    m = e.merge(main_t[["ts", "token", "net"]], on=["ts", "token"], how="outer",
                suffixes=("", "_main"), indicator=True)
    both = m.dropna(subset=["net", "net_main"])
    print(f"совпало сделок {len(both)}, корреляция {both['net'].corr(both['net_main']):.3f}, "
          f"среднее {both['net'].mean():+.2%} против {both['net_main'].mean():+.2%}; "
          f"без пары: {m.loc[m['_merge'] != 'both', ['ts', 'token', '_merge']].values.tolist()}")
    print("  сверка:  " + ci(e["net"], e["day"]))

    print("\n== Похожие монеты: оборот накануне в 0.5–2 раза, вход в полночь через 19–43 ч")
    days = pd.date_range("2021-01-01", max(d.index[-1] for d in have.values()))
    names = list(have)
    o = pd.DataFrame({s: open_of(s) for s in names}).reindex(days)
    qv = pd.DataFrame({s: have[s]["qv"] for s in names}).reindex(days)
    fd = pd.DataFrame({s: day_funding(s) for s in names}).reindex(days).fillna(0.0)
    cf = fd.cumsum()
    listed = {(r.sym, r.day) for r in e.itertuples()}

    def move(a: pd.Timestamp, b: pd.Timestamp, pool: list[str]) -> pd.Series:
        """Итог шорта с открытия a по открытие b без стопа: цена и фандинг (по ставке)."""
        paid = cf.loc[b - DAY, pool] - cf.loc[a - DAY, pool]
        return 1 - o.loc[b, pool] / o.loc[a, pool] + paid

    out = []
    for r in e.itertuples():
        a, base = r.day + 2 * DAY, r.day - DAY
        near = {s for s, dd in listed if abs((dd - r.day).days) <= 10}
        q = qv.loc[base]
        pool = [s for s in names if s not in near and r.qv / 2 <= q[s] <= r.qv * 2]
        rec = dict(ts=r.ts, day=r.day, sym=r.sym, age=r.age, n=len(pool))
        for lab, x, y in (("w", 0, 7), ("w2", 7, 14), ("w3", 14, 21), ("w4", 21, 28)):
            if a + y * DAY <= days[-1]:
                g = move(a + x * DAY, a + y * DAY, [r.sym, *pool])
                rec[lab], rec["c" + lab] = g[r.sym], g[pool].mean()
        out.append(rec)
    c = pd.DataFrame(out)
    print(f"  похожих монет на событие: медиана {c['n'].median():.0f}, минимум {c['n'].min()}")
    for lab, nm in (("w", "дни 2–9"), ("w2", "дни 9–16"), ("w3", "дни 16–23"), ("w4", "дни 23–30")):
        print(f"  {nm}: монета {ci(c[lab], c['day'])}")
        dif = ci(c[lab] - c["c" + lab], c["day"])
        print(f"  {'':9s} похожие {c['c' + lab].mean():+.2%}; разница {dif}")
    ex = c["w"] - c["cw"]
    for y, g in c.groupby(c["day"].dt.year):
        print(f"    {y}: n {len(g)}, монета {g['w'].mean():+.2%}, похожие {g['cw'].mean():+.2%}, "
              f"разница {ex[g.index].mean():+.2%}")

    print("\n== Возраст перпа (не дублирует ли №23 — шорт новых монет)")
    for nm, q in (("до 60 дней", e["age"] < 60), ("60–365 дней", e["age"].between(60, 365)),
                  ("больше года", e["age"] > 365)):
        print(f"  {nm:12s} {ci(e.loc[q, 'net'], e.loc[q, 'day'])}")

    print("\n== Чувствительность (описательно): вход, срок, стоп")
    for d_in, hold, st in ((1, 3, 0.3), (1, 7, 0.3), (1, 14, 0.3), (1, 28, 0.3), (1, 7, 0.2),
                           (1, 7, 0.5), (1, 7, 9.0), (3, 7, 0.3), (7, 7, 0.3)):
        v = pd.Series([short(px[k], fund[r.sym], r.ts + d_in * DAY, hold, st)
                       for k, r in e.iterrows()], index=e.index)
        print(f"  вход через {d_in} сут, {hold:2d} дн, стоп {st:4.0%}: {ci(v, e['day'])}")


def open_of(s: str) -> pd.Series:
    rows = []
    for f in sorted((bm_root() / "klines_1d" / s).glob("*.csv")):
        for ln in f.read_text().splitlines():
            v = ln.split(",")
            if v[0].isdigit() and float(v[7]) > 0:
                rows.append((int(v[0]), float(v[1])))
    d = pd.DataFrame(rows, columns=["t", "o"]).drop_duplicates("t")
    return pd.Series(d["o"].to_numpy(), index=pd.to_datetime(d["t"], unit="ms").dt.normalize())


def day_funding(s: str) -> pd.Series:
    x = read_events(s)
    return x.groupby((x.index - pd.Timedelta(seconds=1)).normalize()).sum() if len(x) else x


if __name__ == "__main__":
    main()
