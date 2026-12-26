"""Независимая сверка №32 (корзина по фандингу): другой код, часовые цены, отдельные события
фандинга, вход с задержкой. Из основного скрипта ничего не берётся, кроме списка символов №31.

  export DATA_ROOT="/Users/mac/bot ctypto/data"
  .venv/bin/python -m scripts.verify_funding_basket [wide | bingx]

wide — №40-В: 60 монет, 20 на 20, издержки 0.105% на сторону.
bingx — то же, но сигнал и выплаты по ставкам BingX (№47), с декабря 2025.

Чем отличается от основного расчёта:
  * цены — часовые свечи, вход и выход через 0, 1, 6 и 24 часа после решения;
  * фандинг — каждое событие по цене своего часа, а не сумма за сутки;
  * одинаковые ставки разводит жребий, а не деление места поровну;
  * плацебо — та же корзина и те же веса, но сигнал перемешан между 30 монетами.
"""
from __future__ import annotations

import sys

import numpy as np
import pandas as pd

from scripts.binance_metrics_fetch import HOST, fetch, run_calls
from scripts.binance_metrics_fetch import root as bm_root
from scripts.measure_trend_basket import symbols

BINGX = "bingx" in sys.argv[1:]
START, END = pd.Timestamp("2025-12-05" if BINGX else "2021-01-01"), pd.Timestamp("2026-11-30")
TOP, SIDE, COST = (60, 20, 0.00105) if BINGX or "wide" in sys.argv[1:] else (30, 10, 0.00075)
DELAYS = (0, 1, 6, 24)
PARTS = {"всё": (2025, 2026)} if BINGX else \
    {"P1": (2021, 2022), "P2": (2023, 2024), "P3": (2025, 2026), "всё": (2021, 2026)}


def read_daily(s: str) -> pd.DataFrame | None:
    fs = sorted((bm_root() / "klines_1d" / s).glob("*.csv"))
    if not fs:
        return None
    rows = []
    for f in fs:
        for ln in f.read_text().splitlines():
            v = ln.split(",")
            if v[0].isdigit():
                rows.append((int(v[0]), float(v[4]), float(v[7])))
    d = pd.DataFrame(rows, columns=["t", "close", "qv"]).drop_duplicates("t").sort_values("t")
    d = d[d["qv"] > 0]
    d["day"] = pd.to_datetime(d["t"], unit="ms").dt.normalize()
    return d.set_index("day")


def bingx_events(s: str) -> pd.Series:
    f = bm_root().parent / "bingx_funding" / f"{s}.csv"
    if not f.exists():
        return pd.Series(dtype=float)
    e = pd.read_csv(f).drop_duplicates("t").sort_values("t")
    t = pd.to_datetime(e["t"], unit="ms").dt.round("min")
    return pd.Series(e["r"].to_numpy(float), index=t)


def read_events(s: str) -> pd.Series:
    out = []
    for f in sorted((bm_root() / "funding" / s).glob("*.csv")):
        for ln in f.read_text().splitlines():
            v = ln.split(",")
            if v[0].isdigit():
                out.append((round(int(v[0]) / 60000) * 60000, float(v[-1])))
    if not out:
        return pd.Series(dtype=float)
    e = pd.DataFrame(out, columns=["t", "r"]).drop_duplicates("t").sort_values("t")
    return pd.Series(e["r"].to_numpy(), index=pd.to_datetime(e["t"], unit="ms"))


def hourly_path(s: str, ym: str):
    return bm_root() / "klines" / s / f"{s}-1h-{ym}.csv"


def read_hourly(s: str, yms: set[str]) -> pd.Series:
    """Открытие каждого живого часа."""
    out = []
    for ym in sorted(yms):
        f = hourly_path(s, ym)
        if f.exists():
            for ln in f.read_text().splitlines():
                v = ln.split(",")
                if v[0].isdigit() and float(v[5]) > 0:
                    out.append((int(v[0]), float(v[1])))
    if not out:
        return pd.Series(dtype=float)
    a = pd.DataFrame(out, columns=["t", "o"]).drop_duplicates("t").sort_values("t")
    return pd.Series(a["o"].to_numpy(), index=pd.to_datetime(a["t"], unit="ms"))


def picks() -> tuple[pd.DataFrame, dict]:
    """На каждый день d: 30 монет, средний фандинг за 3 дня, волатильность — по данным до d."""
    ev, feats = {}, []
    for s in symbols():
        d = read_daily(s)
        if d is None or len(d) < 90:
            continue
        e = bingx_events(s) if BINGX else read_events(s)
        if not len(e):
            continue
        ev[s] = e
        day = (e.index - pd.Timedelta(seconds=1)).normalize()
        f = e.groupby(day).sum()
        r = d["close"].pct_change()
        x = pd.DataFrame({"sym": s, "med": d["qv"].rolling(30).median(), "vol": r.rolling(30).std(),
                          "mv": r.abs().rolling(30).median(), "n": np.arange(1, len(d) + 1)})
        cal = pd.date_range(d.index[0], d.index[-1])
        x["sig"] = f.reindex(cal).rolling(3, min_periods=3).mean().reindex(d.index)
        feats.append(x.reset_index(names="day"))
    a = pd.concat(feats)
    a = a[(a["n"] >= 90) & a["sig"].notna() & (a["mv"] >= 0.005) & (a["vol"] > 0)]
    a["d"] = a["day"] + pd.Timedelta(days=1)
    a = a[(a["d"] >= START) & (a["d"] <= END - pd.Timedelta(days=8))]
    a["rk"] = a.groupby("d")["med"].rank(ascending=False, method="first")
    return a[a["rk"] <= TOP].sort_values(["d", "rk"]), ev


def outcomes(a: pd.DataFrame, ev: dict) -> pd.DataFrame:
    """Ход цены и фандинг за 7 дней для каждой пары «день × монета» при каждой задержке входа."""
    need: dict[str, set] = {}
    for s, g in a.groupby("sym"):
        ds = set(g["d"]) | {x + pd.Timedelta(days=9) for x in g["d"]}
        need[s] = {x.strftime("%Y-%m") for x in ds}
    run_calls([lambda s=s, ym=ym: fetch(f"{HOST}/monthly/klines/{s}/1h/{s}-1h-{ym}.zip",
                                        hourly_path(s, ym)) for s, ms in need.items() for ym in ms])
    cols = {f"{k}{h}": [] for h in DELAYS for k in ("r", "f")}
    keys = []
    for s, g in a.groupby("sym"):
        px = read_hourly(s, need[s])
        e = ev[s]
        t_px, v_px = px.index.to_numpy(), px.to_numpy()
        ep = v_px[np.clip(np.searchsorted(t_px, e.index.to_numpy(), "right") - 1, 0, None)] \
            if len(px) else np.zeros(len(e))
        cum = np.concatenate([[0], np.cumsum(e.to_numpy() * ep)])      # Σ ставка × цена
        for d in g["d"]:
            keys.append((d, s))
            for h in DELAYS:
                t0, t1 = (np.datetime64(d + pd.Timedelta(hours=h + x)) for x in (0, 7 * 24))
                i, j = np.searchsorted(t_px, t0), np.searchsorted(t_px, t1)
                if i >= len(t_px) or t_px[i] - t0 > np.timedelta64(6, "h"):
                    cols[f"r{h}"].append(np.nan)
                    cols[f"f{h}"].append(np.nan)
                    continue
                p0, p1 = v_px[i], v_px[min(j, len(v_px) - 1)]          # перп закрыт — последняя цена  # noqa: E501
                a0, a1 = (np.searchsorted(e.index.to_numpy(), x, "right") for x in (t0, t1))
                cols[f"r{h}"].append(p1 / p0 - 1)
                cols[f"f{h}"].append((cum[a1] - cum[a0]) / p0)
    o = pd.DataFrame(cols, index=pd.MultiIndex.from_tuples(keys, names=["d", "sym"]))
    return a.set_index(["d", "sym"]).join(o).reset_index()


def book(sig: np.ndarray, vol: np.ndarray, rng) -> np.ndarray:
    """Веса SIDE на SIDE; одинаковые ставки — по жребию."""
    z = np.lexsort((rng.random(len(sig)), np.round(sig, 9)))
    w = np.zeros(len(sig))
    lo, hi = z[:SIDE], z[-SIDE:]
    w[lo] = 0.5 / vol[lo] / (1 / vol[lo]).sum()
    w[hi] = -0.5 / vol[hi] / (1 / vol[hi]).sum()
    return w


def series(o: pd.DataFrame, h: int, seed: int, shuffle: bool = False) -> pd.DataFrame:
    """Результат части, открытой в день d: цена, фандинг, издержки."""
    rng = np.random.default_rng(seed)
    held: dict[int, dict] = {}
    out = []
    for n, (d, g) in enumerate(o.groupby("d", sort=True)):
        sig, vol = g["sig"].to_numpy(), g["vol"].to_numpy()
        if shuffle:
            sig = rng.permutation(sig)
        w = book(sig, vol, rng) if len(g) >= 2 * SIDE else np.zeros(len(g))
        r, f = np.nan_to_num(g[f"r{h}"].to_numpy()), np.nan_to_num(g[f"f{h}"].to_numpy())
        old = held.get(n % 7, {})
        new = dict(zip(g["sym"], w, strict=True))
        turn = sum(abs(new.get(s, 0) - old.get(s, 0)) for s in set(new) | set(old))
        pr, fu = float((w * r).sum()), float(-(w * f).sum())
        eq = 1 + pr + fu
        held[n % 7] = {s: x * (1 + y) / eq for s, x, y in zip(g["sym"], w, r, strict=True)}
        out.append((d, pr, fu, turn * COST))
    return pd.DataFrame(out, columns=["d", "price", "fund", "cost"]).set_index("d")


def show(x: pd.DataFrame, name: str) -> dict:
    net = (x["price"] + x["fund"] - x["cost"]) / 7
    res = {}
    txt = []
    for k, (a, b) in PARTS.items():
        m = (x.index.year >= a) & (x.index.year <= b)
        wk = net[m].groupby(np.arange(m.sum()) // 7).sum()            # неделя стартов
        res[k] = net[m].mean() * 365
        txt.append(f"{k} {res[k]:+.1%} (Шарп недель {wk.mean() / wk.std() * np.sqrt(365 / 7):+.2f})")  # noqa: E501
    print(f"  {name:26s} " + "; ".join(txt))
    return res


def main() -> None:
    a, ev = picks()
    o = outcomes(a, ev)
    print(f"пар «день × монета»: {len(o)}, монет {o['sym'].nunique()}, "
          f"без цены входа {int(o['r0'].isna().sum())}")
    print("\n== Итог в год после издержек, среднее по 7 частям")
    base = {h: series(o, h, 7) for h in DELAYS}
    for h, x in base.items():
        show(x, f"вход через {h} ч")
    x = base[1]
    print("\n== По годам, вход через 1 час: цена / фандинг / издержки / итог")
    for y, g in (x / 7).groupby(x.index.year):
        s = g.sum()
        print(f"  {y}: {s['price']:+.1%} / {s['fund']:+.1%} / {-s['cost']:+.1%} / "
              f"{s['price'] + s['fund'] - s['cost']:+.1%}")
    print(f"\n== Плацебо: сигнал перемешан между {TOP} монетами, 300 повторов, вход через 1 час")
    real = {k: ((x["price"] + x["fund"] - x["cost"]) / 7)[(x.index.year >= y0) & (x.index.year <= y1)]  # noqa: E501
            .mean() * 365 for k, (y0, y1) in PARTS.items()}
    fake: dict[str, list] = {k: [] for k in PARTS}
    for i in range(300):
        z = series(o, 1, 1000 + i, shuffle=True)
        nz = (z["price"] + z["fund"] - z["cost"]) / 7
        for k, (y0, y1) in PARTS.items():
            fake[k].append(nz[(nz.index.year >= y0) & (nz.index.year <= y1)].mean() * 365)
    for k, v in fake.items():
        v = np.array(v)
        print(f"  {k}: корзина {real[k]:+.1%}, плацебо среднее {v.mean():+.1%} "
              f"[5–95%: {np.percentile(v, 5):+.1%}; {np.percentile(v, 95):+.1%}], "
              f"p = {(1 + (v >= real[k]).sum()) / (1 + len(v)):.3f}")
    print("\n== Ранговая связь сигнала с ходом следующих 7 дней (вход через 1 час)")
    o["tot1"] = o["r1"] - o["f1"]
    for lab, c in (("только цена", "r1"), ("цена и фандинг", "tot1")):
        rk = o[["d", "sig", c]].dropna().set_index("d").groupby("d").rank()   # Спирмен без scipy
        ic = rk.groupby("d").apply(lambda g, c=c: g["sig"].corr(g[c]))
        for k, (y0, y1) in PARTS.items():
            v = ic[(ic.index.year >= y0) & (ic.index.year <= y1)].dropna()
            wk = v.groupby(np.arange(len(v)) // 7).mean()
            print(f"  {lab:15s} {k}: IC {v.mean():+.3f} (t по неделям "
                  f"{wk.mean() / wk.std() * np.sqrt(len(wk)):+.1f})")


if __name__ == "__main__":
    main()
