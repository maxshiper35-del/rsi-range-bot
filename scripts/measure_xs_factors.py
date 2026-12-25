"""Замер №44: сортировка монет не по фандингу, а по возрасту, волатильности, вниманию и рывкам
(docs/measurements/2026-12-26-xs-factors.md). Корзина, издержки и счёт — те же, что у №40-В.

  export DATA_ROOT="/Users/mac/bot ctypto/data"
  .venv/bin/python -m scripts.measure_xs_factors selftest
  .venv/bin/python -m scripts.measure_xs_factors run
"""
from __future__ import annotations

import argparse
import math
from dataclasses import replace

import numpy as np
import pandas as pd

from scripts import measure_funding_basket as fb
from scripts.measure_funding_basket_next import WIDE
from scripts.measure_trend_btceth import fmt, stats

LEVEL = 1.25                 # 97.5% ДИ: четыре гипотезы разом
NAMES = {"возраст": "лонг старых перпов, шорт молодых",
         "волатильность": "лонг спокойных, шорт резких",
         "внимание": "лонг забытых, шорт с всплеском оборота",
         "рывок": "лонг без рывков, шорт с самым большим днём"}


def signals(p: dict, x: dict) -> dict[str, np.ndarray]:
    """Матрицы «монета × сутки», всё известно на закрытие суток. Меньше — лонг, больше — шорт."""
    c = p["c"]
    att, mx = np.full(c.shape, np.nan), np.full(c.shape, np.nan)
    for j in range(len(c)):
        i = np.flatnonzero(x["live"][j])
        q = pd.Series(p["qv"][j, i])
        att[j, i] = q.rolling(7).mean() / q.shift(7).rolling(83).median()  # неделя к 3 месяцам
        mx[j, i] = pd.Series(c[j, i]).pct_change().rolling(30).max()
    return {"возраст": -x["age"].astype(float), "волатильность": x["vol"], "внимание": att,
            "рывок": mx}


def boot(s: pd.Series, m: pd.Series | None = None, reps: int = 4000) -> tuple[float, float]:
    """97.5% ДИ среднего в год или, с рынком, альфы: месяцы целиком."""
    g = [(a.to_numpy(), None if m is None else m.loc[a.index].to_numpy())
         for _, a in s.groupby(s.index.strftime("%Y-%m"))]
    rng, out = np.random.default_rng(44), []
    for _ in range(reps):
        i = rng.integers(0, len(g), len(g))
        a = np.concatenate([g[k][0] for k in i])
        if m is None:
            out.append(a.mean() * 365)
            continue
        b = np.concatenate([g[k][1] for k in i])
        out.append((a.mean() - np.cov(a, b)[0, 1] / np.var(b, ddof=1) * b.mean()) * 365)
    return float(np.percentile(out, LEVEL)), float(np.percentile(out, 100 - LEVEL))


def cmd_run(_a) -> None:
    idx = pd.date_range(fb.D0, fb.D1, freq="D")
    p = fb.panel(idx)
    x = fb.features(p)
    t0 = int(np.flatnonzero(idx == fb.FULL[1])[0])
    M = pd.Series(fb.simulate(p, x, replace(WIDE, cost=0.0), t0, market=True)["net"], index=idx)
    F = pd.Series(fb.simulate(p, x, WIDE, t0)["net"], index=idx)
    q = (idx >= fb.FULL[1]) & (idx <= fb.FULL[2])
    got = {}
    for nm, sig in signals(p, x).items():
        z = fb.simulate(p, dict(x, sig=sig), WIDE, t0)
        S = got[nm] = pd.Series(z["net"], index=idx)
        yr = 365 / q.sum()
        print(f"\n== {nm}: {NAMES[nm]}")
        r = {}
        for per, lo, hi in fb.PERIODS + (fb.FULL,):
            y = (idx >= lo) & (idx <= hi)
            r[per] = (stats(S[y]), fb.alpha(S[y], M[y]))
            print(f"  {per:13s} {fmt(r[per][0])} | альфа {r[per][1][0]:+.1%} в год, бета "
                  f"{r[per][1][1]:+.2f}")
        (nlo, nhi), (alo, ahi) = boot(S[q]), boot(S[q], M[q])
        print(f"  среднее {S[q].mean() * 365:+.1%} в год [97.5% ДИ {nlo:+.1%}; {nhi:+.1%}], альфа "
              f"[{alo:+.1%}; {ahi:+.1%}]; цена {z['price'][q].sum() * yr:+.1%}, фандинг "
              f"{z['fund'][q].sum() * yr:+.1%}, издержки {-z['cost'][q].sum() * yr:+.1%}")
        print("  по годам: " + ", ".join(f"{y} {stats(S[(idx.year == y) & q])['total']:+.1%}"
                                         for y in range(2021, 2027)))
        by = pd.Series(z["coin"][:, q].sum(1), index=p["names"]).sort_values(ascending=False)
        top = by.iloc[0] / by.sum() if by.sum() > 0 else math.nan
        p1, p2, p3, f = (r[n[0]] for n in fb.PERIODS + (fb.FULL,))
        crit = {
            "1 вся история: итог > 0, граница 97.5% ДИ > 0": f[0]["total"] > 0 and nlo > 0,
            "2 P3: итог > 0": p3[0]["total"] > 0,
            "3 P1 и P2: итог > 0": p1[0]["total"] > 0 and p2[0]["total"] > 0,
            "4 вся история: граница 97.5% ДИ альфы > 0": alo > 0,
            "5 P3: альфа > 0": p3[1][0] > 0,
            "6 вся история: Шарп ≥ 0.6": f[0]["sharpe"] >= 0.6,
            "7 лучшая монета < 30% суммы, без пяти лучших > 0": top < 0.30
            and by.iloc[5:].sum() > 0,
        }
        for k, ok in crit.items():
            print(f"  {'✓' if ok else '✗'} {k}")
        print(f"  ИТОГ: {'КАНДИДАТ' if all(crit.values()) else 'не кандидат'}; связь с корзиной по "
              f"фандингу {S[q].corr(F[q]):+.2f}, худший день {S[q].min():+.1%}")
    a = pd.DataFrame(dict(got, фандинг=F))[q]
    print("\n== Связь рядов\n" + a.corr().round(2).to_string())
    print(f"  фандинг (№40-В) {fmt(stats(F[q]))}")
    a.to_pickle(fb.bf.root().parent / "xs_factors.pkl")


def selftest() -> None:
    """Сигнал не видит будущего и ставит стороны правильно."""
    rng = np.random.default_rng(1)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.05, (50, 160)), axis=1))
    live = np.ones(c.shape, bool)
    live[:25, :20] = False                                   # первые 25 монет моложе на 20 дней
    c = np.where(live, c, np.nan)
    p = dict(names=[f"C{i}USDT" for i in range(50)], c=c, o=c, f=np.zeros(c.shape),
             qv=np.where(live, 1e6, np.nan))
    x = fb.features(p)
    sig = signals(p, x)
    p2 = {k: v if k == "names" else np.where(np.arange(160) > 140, v * 3, v)
          for k, v in p.items()}
    s2 = signals(p2, fb.features(p2))
    for k in NAMES:
        assert np.array_equal(sig[k][:, :141], s2[k][:, :141], equal_nan=True), k
    w, _ = fb.weights(p, dict(x, sig=sig["возраст"]), 150, WIDE)
    assert w[25:].min() >= 0 >= w[:25].max() and math.isclose(np.abs(w).sum(), 1), "стороны"
    print("самопроверка — OK")


def main() -> None:
    cmds = {"selftest": lambda _a: selftest(), "run": cmd_run}
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("cmd", choices=cmds)
    a = ap.parse_args()
    cmds[a.cmd](a)


if __name__ == "__main__":
    main()
