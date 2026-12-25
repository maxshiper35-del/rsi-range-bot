"""Замер №40: правило №32 на монетах с 31-го по 60-е место по обороту
(docs/measurements/2026-12-25-funding-basket-next30.md).

  export DATA_ROOT="/Users/mac/bot ctypto/data"
  .venv/bin/python -m scripts.measure_funding_basket_next
"""
from __future__ import annotations

import math
from dataclasses import replace

import numpy as np
import pandas as pd

from scripts import measure_funding_basket as fb
from scripts.measure_trend_btceth import FEE, block_ci, fmt, stats

NEXT = replace(fb.RULE, skip=30, cost=FEE + 0.0005)
WIDE = replace(NEXT, skip=0, top=60, side=20)      # №40-В, заморожено до конца проверки вперёд


def main() -> None:
    idx = pd.date_range(fb.D0, fb.D1, freq="D")
    p = fb.panel(idx)
    x = fb.features(p)
    t0 = int(np.flatnonzero(idx == fb.FULL[1])[0])

    def series(r: fb.Rule, market: bool = False) -> tuple[pd.Series, dict]:
        z = fb.simulate(p, x, replace(r, cost=0.0) if market else r, t0, market=market)
        return pd.Series(z["net"], index=idx), z

    S, sm = series(NEXT)
    M, _ = series(NEXT, market=True)
    B, _ = series(fb.RULE)
    res = {}
    for nm, lo, hi in fb.PERIODS + (fb.FULL,):
        q = (idx >= lo) & (idx <= hi)
        (a, b), (alo, ahi), (nlo, nhi) = (fb.alpha(S[q], M[q]), fb.alpha_ci(S[q], M[q]),
                                          block_ci(S[q]))
        res[nm] = dict(st=stats(S[q]), a=a, alo=alo, nlo=nlo)
        yr = 365 / q.sum()
        print(f"\n== {nm} ({lo} … {hi})")
        print(f"  места 31–60  {fmt(stats(S[q]))} | среднее {S[q].mean() * 365:+.1%} в год "
              f"[90% ДИ {nlo:+.1%}; {nhi:+.1%}]")
        print(f"  в год: цена {sm['price'][q].sum() * yr:+.1%}, фандинг {sm['fund'][q].sum() * yr:+.1%}, "  # noqa: E501
              f"издержки {-sm['cost'][q].sum() * yr:+.1%}")
        print(f"  рынок        {fmt(stats(M[q]))}")
        print(f"  альфа {a:+.1%} в год [90% ДИ {alo:+.1%}; {ahi:+.1%}], бета {b:+.2f}; "
              f"места 1–30 (№32) {fmt(stats(B[q]))}; связь рядов {S[q].corr(B[q]):+.2f}")
    q = (idx >= fb.FULL[1]) & (idx <= fb.FULL[2])
    by = pd.Series(sm["coin"][:, q].sum(1), index=p["names"]).sort_values(ascending=False)
    top = by.iloc[0] / by.sum() if by.sum() > 0 else math.nan
    p1, p2, p3, f = (res[n[0]] for n in fb.PERIODS + (fb.FULL,))
    crit = {
        "1 вся история: итог > 0, граница ДИ > 0": f["st"]["total"] > 0 and f["nlo"] > 0,
        "2 P3: итог > 0": p3["st"]["total"] > 0,
        "3 P1 и P2: итог > 0": p1["st"]["total"] > 0 and p2["st"]["total"] > 0,
        "4 вся история: альфа > 0, граница ДИ > 0": f["a"] > 0 and f["alo"] > 0,
        "5 P3: альфа > 0": p3["a"] > 0,
        "6 вся история: Шарп ≥ 0.6": f["st"]["sharpe"] >= 0.6,
        "7 лучшая монета < 30% суммы, без пяти лучших > 0": top < 0.30 and by.iloc[5:].sum() > 0,
    }
    print(f"\nторговались монет: {int((by != 0).sum())}; лучшие: "
          + ", ".join(f"{s[:-4]} {v:+.1%}" for s, v in by.head(6).items())
          + f"; доля лучшей {top:.0%}; без пяти лучших {by.iloc[5:].sum():+.1%}; худшие: "
          + ", ".join(f"{s[:-4]} {v:+.1%}" for s, v in by.tail(5).items()))
    for a, ok in crit.items():
        print(f"  {'✓' if ok else '✗'} {a}")
    print(f"\nИТОГ: {'подтверждает №32' if all(crit.values()) else 'не все семь'}")

    print("\n== Описательно")
    for y in range(2021, 2027):
        z = (idx.year == y) & q
        print(f"  {y}: {fmt(stats(S[z]))} | цена {sm['price'][z].sum():+.1%}, фандинг "
              f"{sm['fund'][z].sum():+.1%} | рынок {stats(M[z])['total']:+.1%}")
    z3 = (idx >= fb.PERIODS[2][1]) & (idx <= fb.PERIODS[2][2])
    for nm, r in (("места 61–90", replace(NEXT, skip=60)),
                  ("места 1–60, 20 на 20", WIDE),
                  ("31–60, издержки как в №32", replace(NEXT, cost=fb.RULE.cost))):
        v, _ = series(r)
        print(f"  {nm:26s} вся история {fmt(stats(v[q]))} || P3 {fmt(stats(v[z3]))}")
    mix = (S + B) / 2
    print(f"  {'№32 и №40 пополам':26s} вся история {fmt(stats(mix[q]))} || P3 "
          f"{fmt(stats(mix[z3]))}")


if __name__ == "__main__":
    main()
