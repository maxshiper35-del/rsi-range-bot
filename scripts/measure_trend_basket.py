"""Замер №31: тренд на корзине 20 монет (Zarattini–Pagani–Barbon 2025) на перпах Binance
(docs/measurements/2026-12-24-trend-basket.md).

  export DATA_ROOT="/Users/mac/bot ctypto/data"
  .venv/bin/python -m scripts.perp_daily_fetch
  .venv/bin/python -m scripts.measure_trend_basket run

run — корзина раз в месяц (история ≥ 365 дней, оборот ≥ $2 млн, 20 самых торгуемых), ансамбль 9
      окон Donchian (код №24), размер min(25%/волатильность, 200%), пересчёт при уходе > 20%,
      издержки и фандинг; держание корзины, «без сигнала», семь пунктов критерия.
"""
from __future__ import annotations

import argparse
import math
import re

import numpy as np
import pandas as pd

from scripts.binance_metrics_fetch import root as bm_root
from scripts.measure_listing_short import INDEXES, ffile
from scripts.measure_listing_short import meta as ex_meta
from scripts.measure_trend_btceth import FEE, FUND_DAY_DEFAULT, SLIP, block_ci, exposure, fmt, stats
from scripts.perp_daily_fetch import dfile

EXCLUDE = {"USDC", "BUSD", "TUSD", "FDUSD", "USDP", "DAI", "USDE", "USD1", "RLUSD", "PYUSD", "EUR",
           "AEUR", "UST", "USTC", "PAXG", "XAUT", "WBTC", "WBETH", "STETH", "BNSOL"}
D0, D1 = pd.Timestamp("2020-01-01"), pd.Timestamp("2026-11-30")
TOP_N, MIN_HIST, MIN_VOL, OUT_VOL, OUT_MOVE = 20, 365, 2e6, 1e6, 0.005
VOL_T, VOL_CAP, BAND = 0.25, 2.0, 0.20
COST = FEE + SLIP
PERIODS = (("P1", "2021-01-01", "2022-12-31"), ("P2", "2023-01-01", "2025-03-31"),
           ("P3 — главный", "2025-04-01", "2026-11-30"))
FULL = ("вся история", "2021-01-01", "2026-11-30")


def symbols() -> list[str]:
    mt = ex_meta()
    out = []
    for p in sorted((bm_root() / "klines_1d").iterdir()):
        s = p.name
        base = re.sub(r"^(1000000|1000|1M)(?=[A-Z])", "", s[:-4])
        if s in INDEXES or base in EXCLUDE or not re.fullmatch(r"[A-Z0-9]+USDT", s):
            continue
        ut, ct, _ = mt.get(s, ("COIN", "PERPETUAL", None))
        if ut not in ("COIN", "PREMARKET") or (ct or "").startswith("TRADIFI"):
            continue
        out.append(s)
    return out


def load(s: str, idx: pd.DatetimeIndex) -> pd.DataFrame | None:
    """Дневные open, close, оборот в USDT на общей сетке; мёртвые дни (объём 0) — NaN."""
    parts = []
    for ym in pd.period_range(D0, D1, freq="M").strftime("%Y-%m"):
        p = dfile(s, ym)
        if p.exists():
            x = pd.read_csv(p, header=None, usecols=[0, 1, 4, 7], names=["t", "open", "close", "qv"])  # noqa: E501
            parts.append(x[pd.to_numeric(x["t"], errors="coerce").notna()].astype(float))
    if not parts:
        return None
    x = pd.concat(parts).drop_duplicates("t").sort_values("t")
    x.index = pd.to_datetime(x["t"].astype("int64"), unit="ms").dt.floor("D")
    x = x[x["qv"] > 0][["open", "close", "qv"]]
    return x.reindex(idx) if len(x) >= MIN_HIST else None


def funding(s: str, idx: pd.DatetimeIndex) -> np.ndarray:
    parts = []
    for ym in pd.period_range(D0, D1, freq="M").strftime("%Y-%m"):
        p = ffile(s, ym)
        if p.exists():
            x = pd.read_csv(p)
            if len(x):
                parts.append(x)
    if not parts:
        return np.full(len(idx), FUND_DAY_DEFAULT)
    x = pd.concat(parts)
    t = pd.to_datetime(pd.to_numeric(x["calc_time"]), unit="ms").dt.round("min")
    day = (t - pd.Timedelta(minutes=1)).dt.floor("D")          # события (00:00; 24:00] суток
    f = x["last_funding_rate"].astype(float).groupby(day.to_numpy()).sum()
    return f.reindex(idx).fillna(FUND_DAY_DEFAULT).to_numpy()


def coin_arrays(d: pd.DataFrame, side: int) -> dict:
    """p — доля включённых окон на сутки t (решение по закрытию t−1), w — целевой размер по
    волатильности на закрытие t−1, r — доходность open→open (в последний живой день open→close)."""
    n = len(d)
    ok = d["close"].notna().to_numpy()
    p = np.zeros(n)
    i = np.flatnonzero(ok)
    live = d.iloc[i]
    e, _, _ = exposure(live["close"].to_numpy(), side)
    p[i] = e
    ret = live["close"].pct_change()
    vol = (ret.rolling(90).std() * math.sqrt(365)).to_numpy()
    w = np.zeros(n)
    w_live = np.where(vol > 0, np.minimum(VOL_T / vol, VOL_CAP), 0.0)
    w[i[1:]] = np.nan_to_num(w_live[:-1])
    o, c = d["open"].to_numpy(), d["close"].to_numpy()
    nxt = np.append(o[1:], np.nan)
    r = np.where(np.isfinite(nxt), nxt / o - 1, c / o - 1)
    qmed = np.full(n, np.nan)
    qmed[i] = live["qv"].rolling(30).median().to_numpy()
    mmed = np.full(n, np.nan)
    mmed[i] = ret.abs().rolling(30).median().to_numpy()
    age = np.zeros(n)
    age[i] = np.arange(1, len(i) + 1)
    return dict(p=p, w=w, r=np.nan_to_num(np.where(ok, r, 0.0)), ok=ok, qmed=qmed, mmed=mmed, age=age)  # noqa: E501


def select(cs: dict, idx: pd.DatetimeIndex, top_n: int) -> np.ndarray:
    """Матрица «монета в корзине на сутки t»; состав — по данным закрытия последнего дня месяца."""
    names = list(cs)
    sel = np.zeros((len(names), len(idx)), bool)
    months = np.flatnonzero(idx.day == 1)
    for a, m0 in enumerate(months):
        if m0 == 0:
            continue
        m1 = months[a + 1] if a + 1 < len(months) else len(idx)
        k = m0 - 1
        ok = [(cs[s]["qmed"][k], j) for j, s in enumerate(names)
              if cs[s]["ok"][k] and cs[s]["age"][k] >= MIN_HIST and cs[s]["qmed"][k] >= MIN_VOL]
        for _, j in sorted(ok, reverse=True)[:top_n]:
            c = cs[names[j]]
            for t in range(m0, m1):
                bad = t > m0 and (not c["ok"][t - 1] or c["qmed"][t - 1] < OUT_VOL
                                  or c["mmed"][t - 1] < OUT_MOVE)
                if bad or not c["ok"][t]:
                    break
                sel[j, t] = True
    return sel


def sizes(p: np.ndarray, w: np.ndarray) -> np.ndarray:
    """Размер p·u: u следует за w только при уходе больше BAND; смена p обновляет u сразу."""
    u, prev, out = 0.0, 0.0, np.zeros(len(p))
    for t in range(len(p)):
        if p[t] != prev or (p[t] > 0 and u > 0 and abs(w[t] / u - 1) > BAND) or u == 0:
            u = w[t]
        prev = p[t]
        out[t] = p[t] * u
    return out


def portfolio(cs, fu, sel, side=1, const_p=None):
    """Дневной ряд системы, вклад монет, средняя доля окон. const_p — «без сигнала»."""
    n = sel.sum(axis=0)
    n = np.where(n > 0, n, 1)
    tot, contrib = np.zeros(sel.shape[1]), {}
    for j, s in enumerate(cs):
        c = cs[s]
        p = c["p"] if const_p is None else np.full(len(c["p"]), const_p)
        q = np.where(sel[j], sizes(p, c["w"]), 0.0) / n
        turn = np.abs(np.diff(q, prepend=0.0))
        x = side * q * (c["r"] - fu[s]) - turn * COST
        if q.any():
            contrib[s] = x
            tot += x
    return tot, contrib


def cmd_run(_a) -> None:
    idx = pd.date_range(D0, D1, freq="D")
    cs, cs_s, fu = {}, {}, {}
    for s in symbols():
        d = load(s, idx)
        if d is None:
            continue
        cs[s], cs_s[s], fu[s] = coin_arrays(d, 1), coin_arrays(d, -1), funding(s, idx)
    print(f"монет с историей от {MIN_HIST} дней: {len(cs)}")
    sel = select(cs, idx, TOP_N)
    names = list(cs)
    k = np.flatnonzero(idx == "2021-06-01")[0]
    used = [names[j] for j in range(len(names)) if sel[j].any()]
    dead = [s for s in used if not cs[s]["ok"][-1]]
    print(f"побывали в корзине: {len(used)}, из них сняты с торгов к концу: {len(dead)}; "
          f"в корзине 2021-01: {sel[:, idx == '2021-01-01'].sum()}, 2021-06: {sel[:, k].sum()}, "
          f"2026-11: {sel[:, -1].sum()}")
    sysr, contrib = portfolio(cs, fu, sel)
    shr, _ = portfolio(cs_s, fu, sel, side=-1)
    n = np.where(sel.sum(axis=0) > 0, sel.sum(axis=0), 1)
    hold = np.zeros(len(idx))
    for j, s in enumerate(names):
        q = sel[j] / n
        hold += q * (cs[s]["r"] - fu[s]) - np.abs(np.diff(q, prepend=0.0)) * COST
    S, H, LS = (pd.Series(x, index=idx) for x in (sysr, hold, sysr + shr))
    share = np.array([cs[s]["p"] for s in names])
    res = {}
    for nm, lo, hi in PERIODS + (FULL,):
        m = (idx >= lo) & (idx <= hi)
        pbar = float(share[:, m][sel[:, m]].mean())
        flat, _ = portfolio(cs, fu, sel, const_p=pbar)
        F = pd.Series(flat, index=idx)
        tim = (S - F)[m]
        lo_ci, hi_ci = block_ci(tim)
        rows = {"тренд": stats(S[m]), "без сигнала": stats(F[m]), "держание корзины": stats(H[m]),
                "тренд лонг+шорт": stats(LS[m])}
        res[nm] = dict(rows=rows, tim=float(tim.mean() * 365), lo=lo_ci)
        print(f"\n== {nm} ({lo} … {hi}), включено окон в среднем {pbar:.0%}")
        for a, st in rows.items():
            print(f"  {a:18s} {fmt(st)} | волат. {({'тренд': S, 'без сигнала': F, 'держание корзины': H, 'тренд лонг+шорт': LS}[a])[m].std() * math.sqrt(365):.1%}")  # noqa: E501
        print(f"  тайминг {tim.mean() * 365:+.1%} в год [90% ДИ {lo_ci:+.1%}; {hi_ci:+.1%}]")
    m = (idx >= FULL[1]) & (idx <= FULL[2])
    by = pd.Series({s: x[m].sum() for s, x in contrib.items()}).sort_values(ascending=False)
    top = by.iloc[0] / by.sum() if by.sum() > 0 else math.nan
    p1, p2, p3, f = (res[x[0]] for x in PERIODS + (FULL,))
    crit = {
        "1 P3: итог > 0": p3["rows"]["тренд"]["total"] > 0,
        "2 P3: Шарп выше держания корзины": p3["rows"]["тренд"]["sharpe"]
        > p3["rows"]["держание корзины"]["sharpe"],
        "3 P3: тайминг > 0": p3["tim"] > 0,
        "4 P1 и P2: итог > 0": p1["rows"]["тренд"]["total"] > 0 and p2["rows"]["тренд"]["total"] > 0,  # noqa: E501
        "5 вся история: тайминг > 0, граница ДИ > 0": f["tim"] > 0 and f["lo"] > 0,
        "6 лучшая монета < 30% суммы, без неё > 0": top < 0.30 and by.iloc[1:].sum() > 0,
        "7 вся история: Шарп ≥ 0.6": f["rows"]["тренд"]["sharpe"] >= 0.6,
    }
    print("\nлучшие монеты (сумма вкладов): " + ", ".join(f"{s[:-4]} {x:+.1%}" for s, x in by.head(6).items())  # noqa: E501
          + f"; доля лучшей {top:.0%}; худшие: "
          + ", ".join(f"{s[:-4]} {x:+.1%}" for s, x in by.tail(4).items()))
    for a, ok in crit.items():
        print(f"  {'✓' if ok else '✗'} {a}")
    print(f"\nИТОГ: {'КАНДИДАТ' if all(crit.values()) else 'не кандидат'}")
    print("\n== Описательно")
    for y in range(2021, 2027):
        q = idx.year == y
        print(f"  {y}: тренд {fmt(stats(S[q & m]))} || держание {fmt(stats(H[q & m]))}")
    b = cs["BTCUSDT"]["r"]
    mon = pd.DataFrame({"s": S[m], "h": H[m], "b": pd.Series(b, index=idx)[m]})
    g = mon.groupby(mon.index.strftime("%Y-%m")).apply(lambda x: (1 + x).prod() - 1)
    up = g["b"] > 0
    print(f"  месяцы роста BTC ({int(up.sum())}): тренд {g['s'][up].mean():+.2%} в среднем, держание "  # noqa: E501
          f"{g['h'][up].mean():+.2%}; падения ({int((~up).sum())}): тренд {g['s'][~up].mean():+.2%}, "  # noqa: E501
          f"держание {g['h'][~up].mean():+.2%}")
    s10, _ = portfolio(cs, fu, select(cs, idx, 10))
    x = pd.Series(s10, index=idx)
    print(f"  корзина 10 монет: вся история {fmt(stats(x[m]))}; P3 "
          f"{fmt(stats(x[(idx >= PERIODS[2][1]) & (idx <= PERIODS[2][2])]))}")


def selftest() -> None:
    """Лукахед: изменение будущих цен не меняет долю, размер и состав до текущего дня."""
    idx = pd.date_range(D0, D1, freq="D")
    a = {s: load(s, idx) for s in ("BTCUSDT", "ETHUSDT", "LTCUSDT")}
    t = 1500
    base = {s: coin_arrays(x, 1) for s, x in a.items()}
    b = {}
    for s, x in a.items():
        y = x.copy()
        y.iloc[t:] = y.iloc[t:].mul(np.linspace(0.3, 3, len(y) - t), axis=0)
        b[s] = coin_arrays(y, 1)
    s0, s1 = select(base, idx, 2), select(b, idx, 2)
    for s in a:
        assert np.allclose(base[s]["p"][:t + 1], b[s]["p"][:t + 1]), "лукахед: сигнал"
        assert np.allclose(base[s]["w"][:t + 1], b[s]["w"][:t + 1]), "лукахед: размер"
    assert (s0[:, :t + 1] == s1[:, :t + 1]).all(), "лукахед: корзина"
    print("самопроверка лукахеда — OK")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("selftest")
    a = ap.parse_args()
    if a.cmd == "selftest":
        selftest()
    else:
        cmd_run(a)


if __name__ == "__main__":
    main()
