"""Замер №47: переживёт ли корзина из 60 монет (№40-В) перенос на BingX: какие монеты там есть,
какие ставки фандинга, сколько стоит вход (docs/measurements/2026-12-26-basket-bingx.md).

  export DATA_ROOT="/Users/mac/bot ctypto/data"
  .venv/bin/python -m scripts.measure_basket_bingx fetch
  .venv/bin/python -m scripts.measure_basket_bingx selftest
  .venv/bin/python -m scripts.measure_basket_bingx run
  .venv/bin/python -m scripts.measure_basket_bingx depth        # один снимок стаканов, дописывает

Отбор 60 монет — по обороту Binance, как в №40-В. Сигнал и выплаты — по ставкам BingX. Цены Binance:
перпы двух бирж ходят вместе. Ставки BingX отдаёт примерно за год. Данные открытые, без ключей.
"""
from __future__ import annotations

import argparse
import json
import math
import time
import urllib.request

import numpy as np
import pandas as pd

from scripts import measure_funding_basket as fb
from scripts.measure_funding_basket_next import WIDE
from scripts.measure_trend_btceth import fmt, stats

API = "https://open-api.bingx.com/openApi/swap/v2/quote"
SEEK = pd.Timestamp("2025-12-01")                    # раньше BingX ставок не отдаёт
ORDERS = (50, 200, 1000)                             # размер рыночной заявки, $
POOL = 120                                           # монеты, что были в первых 120 по обороту
DAY = pd.Timedelta(days=1)


def root():
    p = fb.bf.root().parent / "bingx_funding"
    p.mkdir(exist_ok=True)
    return p


def get(path: str):
    for k in range(5):
        time.sleep(0.35 + 4 * k)                     # с этого же адреса ходит бот
        try:
            with urllib.request.urlopen(f"{API}/{path}", timeout=30) as r:
                x = json.load(r)
            if x["code"] == 0:
                return x["data"] or []
        except (OSError, ValueError):
            pass
    raise RuntimeError(f"BingX {path}")


def bare(s: str) -> str:
    """Монета без множителя контракта: 1000PEPE, 1MBABYDOGE → PEPE, BABYDOGE."""
    for x in ("1000000", "1000", "1M"):
        if s.startswith(x) and len(s) > len(x):
            return s[len(x):]
    return s


def pairs(names: list[str]) -> dict[str, str]:
    """Перп Binance → контракт BingX: то же имя, потом та же монета с другим множителем."""
    have = {c["symbol"].removesuffix("-USDT") for c in get("contracts")
            if c["symbol"].endswith("-USDT")}
    by: dict[str, str] = {}
    for h in sorted(have):
        by.setdefault(bare(h), h)
    out = {}
    for s in names:
        b = s.removesuffix("USDT")
        hit = b if b in have else by.get(bare(b))
        if hit:
            out[s] = f"{hit}-USDT"
    return out


def universe(p: dict, x: dict, idx: pd.DatetimeIndex) -> list[str]:
    """Монеты, что хоть раз с 12.2025 входили в первые POOL по обороту."""
    k = np.flatnonzero(idx >= SEEK - 5 * DAY)
    q = np.nan_to_num(np.where(x["live"][:, k], x["qmed"][:, k], np.nan), nan=0.0)
    rk = (-q).argsort(axis=0).argsort(axis=0)
    return [p["names"][j] for j in np.flatnonzero(((rk < POOL) & (q > 0)).any(axis=1))]


def cmd_fetch(_a) -> None:
    idx = pd.date_range(fb.D0, fb.D1, freq="D")
    p = fb.panel(idx)
    pr = pairs(universe(p, fb.features(p), idx))
    (root() / "pairs.json").write_text(json.dumps(pr, indent=0))
    print(f"монет {len(pr)}")
    for n, (s, b) in enumerate(pr.items(), 1):
        f = root() / f"{s}.csv"
        if not f.exists():
            rows, a, end = [], SEEK.value // 10**6, (fb.D1 + DAY).value // 10**6
            while True:                              # за раз — 1000 последних ставок окна
                got = get(f"fundingRate?symbol={b}&startTime={a}&endTime={end}&limit=1000")
                rows += [(r["fundingTime"], r["fundingRate"], r["markPrice"]) for r in got]
                if len(got) < 1000 or min(r["fundingTime"] for r in got) >= end:
                    break
                end = min(r["fundingTime"] for r in got)
            d = pd.DataFrame(rows, columns=["t", "r", "px"]).drop_duplicates("t").sort_values("t")
            d.to_csv(f, index=False)
        if n % 25 == 0 or n == len(pr):
            print(f"  {n}/{len(pr)} {time.strftime('%H:%M:%S')}", flush=True)


def daily(s: str, idx: pd.DatetimeIndex, close: np.ndarray) -> np.ndarray | None:
    """Ставка BingX за сутки (как fund_raw) или None, если под тикером другая монета."""
    f = root() / f"{s}.csv"
    d = pd.read_csv(f) if f.exists() else pd.DataFrame()
    if not len(d):
        return None
    t = pd.to_datetime(d["t"], unit="ms").dt.round("min")
    day = (t - pd.Timedelta(minutes=1)).dt.floor("D")
    px = pd.to_numeric(d["px"], errors="coerce").groupby(day.to_numpy()).last().reindex(idx)
    ratio = (px / close).median()
    if not same(ratio):
        return None
    return d["r"].astype(float).groupby(day.to_numpy()).sum().reindex(idx).to_numpy()


def same(ratio: float) -> bool:
    """Цены совпадают с точностью до множителя контракта (степень тысячи)."""
    if not np.isfinite(ratio) or ratio <= 0:
        return False
    k = math.log10(ratio)
    return abs(k - 3 * round(k / 3)) < 0.05


def cmd_run(_a) -> None:
    idx = pd.date_range(fb.D0, fb.D1, freq="D")
    p = fb.panel(idx)
    x = fb.features(p)
    g = np.full(p["f"].shape, np.nan)
    wrong = []
    for j, s in enumerate(p["names"]):
        if (root() / f"{s}.csv").exists():
            v = daily(s, idx, p["c"][j])
            if v is None:
                wrong.append(s)
            else:
                g[j] = v
    z = dict(p, f=g)
    n = np.isfinite(g).sum(axis=0)
    t0 = int(np.flatnonzero(n >= 100)[0]) + WIDE.win + 1
    q = np.arange(len(idx)) >= t0 + WIDE.hold        # все семь частей уже открыты
    print(f"ставки BingX есть с {idx[t0].date()}, счёт с {idx[q][0].date()} до {idx[-1].date()}; "
          f"не та монета или пусто: {', '.join(wrong) or 'нет'}")
    miss = []
    for t in np.flatnonzero(q):
        w, m = fb.weights(p, x, t, WIDE)
        k = m > 0
        miss.append((~np.isfinite(g[k, t - 1])).sum())
    res = {}
    for nm, y in (("Binance", p), ("BingX", z)):
        s = fb.simulate(y, x, WIDE, t0)
        r = pd.Series(s["net"], index=idx)[q]
        yr = 365 / q.sum()
        res[nm] = (stats(r), r, s)
        print(f"  {nm:8s} {fmt(stats(r))} | в год: цена {s['price'][q].sum() * yr:+.1%}, фандинг "
              f"{s['fund'][q].sum() * yr:+.1%}, издержки {-s['cost'][q].sum() * yr:+.1%}")
    both = np.isfinite(g[:, q]) & np.isfinite(p["f"][:, q])
    u, v = g[:, q][both], p["f"][:, q][both]
    print(f"  связь дневных рядов {res['Binance'][1].corr(res['BingX'][1]):+.2f}; ставки двух бирж "
          f"по монетам и дням: связь {np.corrcoef(u, v)[0, 1]:+.2f}, среднее {u.mean():+.4%} "
          f"против {v.mean():+.4%} в сутки")
    a, b = res["Binance"][1].mean() * 365, res["BingX"][1].mean() * 365
    have = 60 - float(np.mean(miss))
    print(f"  из 60 монет корзины Binance на BingX есть в среднем {have:.1f}, худший день "
          f"{60 - max(miss)}")
    d = [json.loads(v) for v in (root() / "depth.jsonl").read_text().splitlines()] \
        if (root() / "depth.jsonl").exists() else []
    crit = {"1 на BingX есть в среднем 54 монеты из 60": have >= 54,
            "2 со ставками BingX: итог > 0 и ≥ 70% от итога с Binance": b > 0 and b >= 0.7 * a}
    if d:
        med, p90 = cost(d, 200)
        crit["3 заявка на $200: в среднем ≤ 0.05%, у 90% веса ≤ 0.15%"] = \
            med <= 5e-4 and p90 <= 15e-4
    for k, ok in crit.items():
        print(f"  {'✓' if ok else '✗'} {k}")
    print("ИТОГ:", "переносится" if len(crit) == 3 and all(crit.values()) else
          "не переносится" if len(crit) == 3 else "нет снимков стакана")
    for v in ORDERS if d else ():
        m, h = cost(d, v)
        print(f"  заявка ${v}: проскальзывание в среднем {m:.3%}, 90% веса до {h:.3%}")


def cost(d: list[dict], usd: int) -> tuple[float, float]:
    """Проскальзывание по стакану: среднее по весу корзины и граница, до которой лежит 90% веса."""
    r = pd.DataFrame([(c["w"], c["cost"][str(usd)]) for s in d for c in s["coins"]],
                     columns=["w", "x"]).sort_values("x")
    cum = r["w"].cumsum() / r["w"].sum()
    return float((r["w"] * r["x"]).sum() / r["w"].sum()), float(r["x"][cum >= 0.9].iloc[0])


def walk(book: dict, usd: int, buy: bool) -> float:
    """Средняя цена рыночной заявки против середины стакана. Не хватило 100 уровней — 5%."""
    lv = sorted(([float(a), float(b)] for a, b in book["asksCoin" if buy else "bidsCoin"]),
                reverse=not buy)
    bid, ask = max(float(a) for a, _ in book["bids"]), min(float(a) for a, _ in book["asks"])
    mid, left, qty = (bid + ask) / 2, float(usd), 0.0
    for px, vol in lv:
        take = min(left, px * vol)
        qty += take / px
        left -= take
        if left <= 1e-9:
            return abs(usd / qty / mid - 1)
    return 0.05


def cmd_depth(_a) -> None:
    """Стаканы монет корзины на последний день истории; вес — доля монеты в корзине."""
    idx = pd.date_range(fb.D0, fb.D1, freq="D")
    p = fb.panel(idx)
    w, _ = fb.weights(p, fb.features(p), len(idx) - 1, WIDE)
    pr, coins = json.loads((root() / "pairs.json").read_text()), []
    for j in np.flatnonzero(w):
        s = p["names"][j]
        if s in pr:
            b = get(f"depth?symbol={pr[s]}&limit=100")
            if b and b["bids"] and b["asks"]:
                coins.append(dict(s=s, w=abs(float(w[j])),
                                  cost={str(v): (walk(b, v, True) + walk(b, v, False)) / 2
                                        for v in ORDERS}))
    with (root() / "depth.jsonl").open("a") as f:
        f.write(json.dumps(dict(at=pd.Timestamp.now("UTC").isoformat(), coins=coins)) + "\n")
    print(f"{time.strftime('%H:%M')} стаканов {len(coins)} из {int((w != 0).sum())}")


def selftest() -> None:
    assert [bare(s) for s in ("1000PEPE", "1MBABYDOGE", "1INCH")] == ["PEPE", "BABYDOGE", "1INCH"]
    assert same(1.01) and same(1000.0) and same(0.001) and not same(1.5) and not same(10.0)
    b = dict(bids=[["99", "1"]], asks=[["101", "1"]], bidsCoin=[["99", "1"], ["98", "5"]],
             asksCoin=[["102", "5"], ["101", "1"]])
    assert math.isclose(walk(b, 101, True), 0.01) and walk(b, 10**6, True) == 0.05
    assert walk(b, 202, True) > 0.01 and math.isclose(walk(b, 99, False), 0.01)
    print("самопроверка — OK")


def main() -> None:
    cmds = {"fetch": cmd_fetch, "selftest": lambda _a: selftest(), "run": cmd_run,
            "depth": cmd_depth}
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("cmd", choices=cmds)
    a = ap.parse_args()
    cmds[a.cmd](a)


if __name__ == "__main__":
    main()
