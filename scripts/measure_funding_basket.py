"""Замер №32: корзина по фандингу — лонг монет с низкой ставкой, шорт с высокой
(docs/measurements/2026-12-25-funding-basket.md).

  export DATA_ROOT="/Users/mac/bot ctypto/data"
  .venv/bin/python -m scripts.perp_daily_fetch
  .venv/bin/python -m scripts.measure_funding_basket selftest
  .venv/bin/python -m scripts.measure_funding_basket run
  .venv/bin/python -m scripts.measure_funding_basket forward

run — 30 самых торгуемых перпов, сигнал — средний фандинг за 3 дня, 10 на 10, веса обратно
      волатильности, семь недельных частей; рынок, альфа, семь пунктов критерия; вторая гипотеза —
      книга из №31 и №32.
forward — проверка вперёд №32-В с 1 декабря 2026: докачивает вышедшие месяцы и считает то же правило
      (docs/measurements/2026-12-25-funding-basket-forward.md). RULE заморожено до её конца. Второй
      строкой — №40-В, корзина из 60 монет (2026-12-25-funding-basket-next30.md).
"""
from __future__ import annotations

import argparse
import math
from dataclasses import dataclass, replace

import numpy as np
import pandas as pd

from scripts import binance_metrics_fetch as bf
from scripts import measure_trend_basket as tb
from scripts.measure_listing_short import ffile
from scripts.measure_trend_btceth import FEE, SLIP, block_ci, fmt, stats
from scripts.perp_daily_fetch import dfile

D0, D1 = tb.D0, tb.D1
MIN_LIVE, MIN_MOVE, VOL_WIN = 90, 0.005, 30
PERIODS = (("P1", "2021-01-01", "2022-12-31"), ("P2", "2023-01-01", "2024-12-31"),
           ("P3 — главный", "2025-01-01", "2026-11-30"))
FULL = ("вся история", "2021-01-01", "2026-11-30")
BOOK_VOL, BOOK_CAP, BOOK_WIN = 0.10, 5.0, 90
FWD, FWD_DD, WIDE_DD, FWD_REPS = pd.Timestamp("2026-12-01"), 0.20, 0.24, 300


@dataclass(frozen=True)
class Rule:
    top: int = 30
    side: int = 10
    win: int = 3
    hold: int = 7
    cost: float = FEE + SLIP
    skip: int = 0                 # сколько самых торгуемых монет пропустить (№40)


RULE = Rule()


def fund_raw(s: str, idx: pd.DatetimeIndex) -> np.ndarray:
    """Фандинг за сутки, NaN — ставки нет (в отличие от №31, где пусто = значение по умолчанию)."""
    parts = []
    for ym in pd.period_range(idx[0], idx[-1], freq="M").strftime("%Y-%m"):
        p = ffile(s, ym)
        if p.exists():
            x = pd.read_csv(p)
            if len(x):
                parts.append(x)
    if not parts:
        return np.full(len(idx), np.nan)
    x = pd.concat(parts)
    t = pd.to_datetime(pd.to_numeric(x["calc_time"]), unit="ms").dt.round("min")
    day = (t - pd.Timedelta(minutes=1)).dt.floor("D")
    f = x["last_funding_rate"].astype(float).groupby(day.to_numpy()).sum()
    return f.reindex(idx).to_numpy()


def panel(idx: pd.DatetimeIndex, names: list[str] | None = None) -> dict:
    """Матрицы «монета × сутки»: open, close, фандинг, оборот; мёртвый день — NaN."""
    tb.MIN_HIST = MIN_LIVE
    cols: dict[str, list] = {k: [] for k in ("o", "c", "f", "qv")}
    out = []
    for s in names or tb.symbols():
        d = tb.load(s, idx)
        if d is None:
            continue
        f = fund_raw(s, idx)
        if not np.isfinite(f).any():
            continue
        out.append(s)
        for k, v in (("o", d["open"]), ("c", d["close"]), ("f", f), ("qv", d["qv"])):
            cols[k].append(np.asarray(v, float))
    return dict(names=out, **{k: np.array(v) for k, v in cols.items()})


def features(p: dict) -> dict:
    """Всё, что известно на закрытие суток k: оборот, волатильность, возраст, медианный ход."""
    c, live = p["c"], np.isfinite(p["c"])
    qmed, vol, mmed = (np.full(c.shape, np.nan) for _ in range(3))
    for j in range(len(c)):
        i = np.flatnonzero(live[j])
        ret = pd.Series(c[j, i]).pct_change()
        qmed[j, i] = pd.Series(p["qv"][j, i]).rolling(30).median()
        vol[j, i] = ret.rolling(VOL_WIN).std()
        mmed[j, i] = ret.abs().rolling(30).median()
    return dict(qmed=qmed, vol=vol, mmed=mmed, age=np.cumsum(live, axis=1), live=live)


def sides(sig: np.ndarray, k: int) -> tuple[np.ndarray, np.ndarray]:
    """Доля монеты в «k самых низких» и «k самых высоких»; одинаковые ставки делят места поровну."""
    order = np.argsort(sig, kind="stable")
    n = len(sig)
    lo, hi = np.zeros(n), np.zeros(n)
    a = 0
    while a < n:
        b = a
        while b < n and sig[order[b]] == sig[order[a]]:
            b += 1
        m = b - a
        lo[order[a:b]] = max(0, min(b, k) - a) / m
        hi[order[a:b]] = max(0, b - max(a, n - k)) / m
        a = b
    return lo, hi


def weights(p: dict, x: dict, t: int, r: Rule, rng=None) -> tuple[np.ndarray, np.ndarray]:
    """Веса на сутки t по данным закрытия t−1; второе — вселенная поровну (рынок). С rng сигнал
    перемешан между монетами — плацебо. x["sig"] — другая сортировка вместо фандинга (№44)."""
    k = t - 1
    f3 = p["f"][:, k - r.win + 1:k + 1]
    ok = (x["live"][:, k] & np.isfinite(p["o"][:, t]) & (x["age"][:, k] >= MIN_LIVE)
          & np.isfinite(f3).all(axis=1) & (x["mmed"][:, k] >= MIN_MOVE) & (x["vol"][:, k] > 0))
    j = np.flatnonzero(ok)
    j = j[np.argsort(-x["qmed"][j, k], kind="stable")][r.skip:r.skip + r.top]
    w, m = np.zeros(len(ok)), np.zeros(len(ok))
    if len(j) < 2 * r.side:
        return w, m
    sig = x["sig"][j, k] if "sig" in x else np.round(f3[j].mean(axis=1), 9)
    if rng is not None:
        sig = rng.permutation(sig)
    inv = 1 / x["vol"][j, k]
    lo, hi = sides(sig, r.side)
    w[j] = 0.5 * lo * inv / (lo * inv).sum() - 0.5 * hi * inv / (hi * inv).sum()
    m[j] = 1 / len(j)
    return w, m


def simulate(p: dict, x: dict, r: Rule, t0: int, market: bool = False, rng=None) -> dict:
    """Дневные ряды портфеля: цена, фандинг, издержки (части — в свой день недели), вклад монет."""
    o, c = p["o"], p["c"]
    n, T = o.shape
    nxt = np.hstack([o[:, 1:], np.full((n, 1), np.nan)])
    end = np.where(np.isfinite(nxt), nxt, c)              # последний живой день — выход по закрытию
    fund = np.nan_to_num(p["f"])
    price, fnd, cost = (np.zeros((r.hold, T)) for _ in range(3))
    coin = np.zeros((n, T))
    lng = np.zeros(T)
    for h in range(r.hold):
        q = np.zeros(n)                                   # количество монет на 1 капитала части
        base, pnl = 1.0, 0.0
        last = np.zeros(n)
        for t in range(t0 + h, T):
            if (t - t0 - h) % r.hold == 0:
                eq = max(base + pnl, 1e-9)
                have = q * last / eq
                w, m = weights(p, x, t, r, rng)
                w = m if market else w
                turn = np.abs(w - have)
                cost[h, t] = fee = turn.sum() * r.cost
                coin[:, t] -= turn * r.cost / r.hold
                q = np.where(w != 0, w / np.where(np.isfinite(o[:, t]), o[:, t], 1), 0.0)
                base, pnl = 1.0, -fee
            a = np.where(np.isfinite(o[:, t]), o[:, t], last)
            b = np.where(np.isfinite(end[:, t]), end[:, t], a)
            dp = q * (b - a)
            df = -q * (a + b) / 2 * np.where(np.isfinite(o[:, t]), fund[:, t], 0.0)
            price[h, t], fnd[h, t] = dp.sum(), df.sum()
            pnl += dp.sum() + df.sum()
            coin[:, t] += (dp + df) / r.hold
            lng[t] += dp[q > 0].sum() / r.hold + df[q > 0].sum() / r.hold
            last = b
    return dict(price=price.mean(0), fund=fnd.mean(0), cost=cost.mean(0),
                net=(price + fnd - cost).mean(0), parts=price + fnd - cost, price_parts=price,
                coin=coin, long=lng)


def alpha(s: pd.Series, m: pd.Series) -> tuple[float, float]:
    b = float(np.cov(s, m)[0, 1] / np.var(m, ddof=1))
    return float((s.mean() - b * m.mean()) * 365), b


def alpha_ci(s: pd.Series, m: pd.Series, reps: int = 2000) -> tuple[float, float]:
    g = [(a.to_numpy(), m.loc[a.index].to_numpy()) for _, a in s.groupby(s.index.strftime("%Y-%m"))]
    rng = np.random.default_rng(32)
    out = []
    for _ in range(reps):
        i = rng.integers(0, len(g), len(g))
        a, b = np.concatenate([g[k][0] for k in i]), np.concatenate([g[k][1] for k in i])
        be = np.cov(a, b)[0, 1] / np.var(b, ddof=1)
        out.append((a.mean() - be * b.mean()) * 365)
    return float(np.percentile(out, 5)), float(np.percentile(out, 95))


def book_scale(s: pd.Series) -> pd.Series:
    v = (s.rolling(BOOK_WIN).std() * math.sqrt(365)).shift(1)
    return s * (BOOK_VOL / v).clip(upper=BOOK_CAP).fillna(0.0)


def trend31(idx: pd.DatetimeIndex) -> pd.Series:
    """Дневной ряд №31 — тем же кодом."""
    tb.MIN_HIST = 365
    cs, fu = {}, {}
    for s in tb.symbols():
        d = tb.load(s, idx)
        if d is not None:
            cs[s], fu[s] = tb.coin_arrays(d, 1), tb.funding(s, idx)
    return pd.Series(tb.portfolio(cs, fu, tb.select(cs, idx, tb.TOP_N))[0], index=idx)


def cmd_run(_a) -> None:
    idx = pd.date_range(D0, D1, freq="D")
    p = panel(idx)
    x = features(p)
    t0 = int(np.flatnonzero(idx == FULL[1])[0])
    sm = simulate(p, x, RULE, t0)
    mk = simulate(p, x, replace(RULE, cost=0.0), t0, market=True)
    S, M = pd.Series(sm["net"], index=idx), pd.Series(mk["net"], index=idx)
    print(f"монет с историей от {MIN_LIVE} дней и фандингом: {len(p['names'])}; торговались: "
          f"{int((np.abs(sm['coin']).sum(1) > 0).sum())}")
    res = {}
    for nm, lo, hi in PERIODS + (FULL,):
        q = (idx >= lo) & (idx <= hi)
        a, b = alpha(S[q], M[q])
        alo, ahi = alpha_ci(S[q], M[q])
        nlo, nhi = block_ci(S[q])
        res[nm] = dict(st=stats(S[q]), a=a, alo=alo, nlo=nlo)
        yr = 365 / q.sum()
        print(f"\n== {nm} ({lo} … {hi})")
        print(f"  корзина   {fmt(stats(S[q]))} | волат. {S[q].std() * math.sqrt(365):.1%} | "
              f"среднее {S[q].mean() * 365:+.1%} в год [90% ДИ {nlo:+.1%}; {nhi:+.1%}]")
        print(f"  из них в год: цена {sm['price'][q].sum() * yr:+.1%}, фандинг "
              f"{sm['fund'][q].sum() * yr:+.1%}, издержки {-sm['cost'][q].sum() * yr:+.1%}")
        print(f"  рынок     {fmt(stats(M[q]))}")
        print(f"  альфа {a:+.1%} в год [90% ДИ {alo:+.1%}; {ahi:+.1%}], бета {b:+.2f}")
    q = (idx >= FULL[1]) & (idx <= FULL[2])
    by = pd.Series(sm["coin"][:, q].sum(1), index=p["names"]).sort_values(ascending=False)
    top = by.iloc[0] / by.sum() if by.sum() > 0 else math.nan
    p1, p2, p3, f = (res[n[0]] for n in PERIODS + (FULL,))
    crit = {
        "1 вся история: итог > 0, граница ДИ > 0": f["st"]["total"] > 0 and f["nlo"] > 0,
        "2 P3: итог > 0": p3["st"]["total"] > 0,
        "3 P1 и P2: итог > 0": p1["st"]["total"] > 0 and p2["st"]["total"] > 0,
        "4 вся история: альфа > 0, граница ДИ > 0": f["a"] > 0 and f["alo"] > 0,
        "5 P3: альфа > 0": p3["a"] > 0,
        "6 вся история: Шарп ≥ 0.6": f["st"]["sharpe"] >= 0.6,
        "7 лучшая монета < 30% суммы, без пяти лучших > 0": top < 0.30 and by.iloc[5:].sum() > 0,
    }
    print("\nлучшие монеты: " + ", ".join(f"{s[:-4]} {v:+.1%}" for s, v in by.head(6).items())
          + f"; доля лучшей {top:.0%}; без пяти лучших {by.iloc[5:].sum():+.1%}; худшие: "
          + ", ".join(f"{s[:-4]} {v:+.1%}" for s, v in by.tail(5).items()))
    for a, ok in crit.items():
        print(f"  {'✓' if ok else '✗'} {a}")
    print(f"\nИТОГ: {'КАНДИДАТ' if all(crit.values()) else 'не кандидат'}")

    print("\n== Вторая гипотеза: книга №31 + №32, риск поровну")
    if f["st"]["total"] <= 0:
        print("  не считается: №32 за всю историю в минусе")
    else:
        T = trend31(idx)
        a31, a32 = book_scale(T), book_scale(S)
        B = (a31 + a32) / 2
        r = {}
        for nm, lo, hi in PERIODS + (FULL,):
            z = (idx >= lo) & (idx <= hi)
            r[nm] = (stats(B[z]), stats(a31[z]), stats(a32[z]), block_ci(B[z]))
            print(f"  {nm:13s} книга {fmt(r[nm][0])} [ДИ {r[nm][3][0]:+.1%}; "
                  f"{r[nm][3][1]:+.1%}] || тренд Шарп {r[nm][1]['sharpe']:+.2f} | корзина "
                  f"Шарп {r[nm][2]['sharpe']:+.2f}")
        print(f"  корреляция двух рядов: {T[q].corr(S[q]):+.2f}")
        u, v = r[FULL[0]], r[PERIODS[2][0]]
        c2 = {
            "1 вся история: итог > 0, граница ДИ > 0": u[0]["total"] > 0 and u[3][0] > 0,
            "2 P1, P2, P3: итог > 0": all(r[n[0]][0]["total"] > 0 for n in PERIODS),
            "3 вся история: Шарп ≥ 0.9 и выше обоих": u[0]["sharpe"] >= 0.9
            and u[0]["sharpe"] > max(u[1]["sharpe"], u[2]["sharpe"]),
            "4 P3: Шарп ≥ 0.6": v[0]["sharpe"] >= 0.6,
        }
        for a, ok in c2.items():
            print(f"  {'✓' if ok else '✗'} {a}")
        print(f"\nИТОГ книги: {'КАНДИДАТ' if all(c2.values()) else 'не кандидат'}")

    print("\n== Описательно")
    for y in range(2021, 2027):
        z = (idx.year == y) & q
        print(f"  {y}: {fmt(stats(S[z]))} | цена {sm['price'][z].sum():+.1%}, фандинг "
              f"{sm['fund'][z].sum():+.1%}, издержки {-sm['cost'][z].sum():+.1%} | рынок "
              f"{stats(M[z])['total']:+.1%}")
    yr = 365 / q.sum()
    sh = sm["price"] + sm["fund"] - sm["long"]
    print(f"  в год до издержек: лонги {sm['long'][q].sum() * yr:+.1%}, шорты "
          f"{sh[q].sum() * yr:+.1%}")
    btc = p["names"].index("BTCUSDT")
    br = pd.Series(p["c"][btc], index=idx).pct_change().fillna(0)
    print(f"  корреляция с BTC {S[q].corr(br[q]):+.2f}; худший день {S[q].min():+.1%}, "
          f"худшие 7 дней {S[q].rolling(7).sum().min():+.1%}")
    z3 = (idx >= PERIODS[2][1]) & (idx <= PERIODS[2][2])
    ps = [stats(pd.Series(v, index=idx)[q])["sharpe"] for v in sm["parts"]]
    print(f"  Шарп по дням недели: {min(ps):+.2f} … {max(ps):+.2f}")
    for nm, r2 in (("сигнал 7 дней", replace(RULE, win=7)),
                   ("пересмотр каждый день", replace(RULE, hold=1)),
                   ("20 монет, 7 на 7", replace(RULE, top=20, side=7)),
                   ("50 монет, 17 на 17", replace(RULE, top=50, side=17)),
                   ("издержки ×2", replace(RULE, cost=2 * RULE.cost))):
        v = pd.Series(simulate(p, x, r2, t0)["net"], index=idx)
        a, _ = alpha(v[q], M[q])
        print(f"  {nm:22s} вся история {fmt(stats(v[q]))} | альфа {a:+.1%} || P3 "
              f"{fmt(stats(v[z3]))}")


def forward_fetch(end: str) -> None:
    """Месяцы с 2026-12 по end для всех перпов, включая новые и открытые заново."""
    bf.cmd_symbols(None)
    bf.cmd_index(None)
    calls = []
    for s in bf.usdt_perps():
        days = bf.index(s)
        if not days:
            continue
        a = FWD.strftime("%Y-%m") if (dfile(s, "x").parent).exists() else min(days)[:7]
        for ym in pd.period_range(a, end, freq="M").strftime("%Y-%m"):
            calls.append(lambda s=s, ym=ym: bf.fetch(
                f"{bf.HOST}/monthly/klines/{s}/1d/{s}-1d-{ym}.zip", dfile(s, ym)))
            calls.append(lambda s=s, ym=ym: bf.fetch(
                f"{bf.HOST}/monthly/fundingRate/{s}/{s}-fundingRate-{ym}.zip", ffile(s, ym)))
    bf.run_calls(calls)


def cmd_forward(_a) -> None:
    last = (pd.Timestamp.now("UTC").tz_localize(None) - pd.Timedelta(days=3)).to_period("M") - 1
    if last < FWD.to_period("M"):
        print(f"месячных файлов за {FWD:%m.%Y} ещё нет: Binance выкладывает их в первые числа "
              f"следующего месяца")
        return
    forward_fetch(str(last))
    tb.D1 = last.end_time.floor("D")                       # tb.load читает месяцы до tb.D1
    idx = pd.date_range(D0, tb.D1, freq="D")
    p = panel(idx)
    x = features(p)
    from scripts.measure_funding_basket_next import WIDE  # №40-В: места 1–60, 20 на 20
    forward_line("№32-В", RULE, FWD_DD, p, x, idx)
    forward_line("№40-В", WIDE, WIDE_DD, p, x, idx)
    from scripts import measure_basket_bingx as bx  # №47-В: та же корзина, ставки BingX
    bx.fetch(p, x, idx)
    forward_line("№47-В", WIDE, WIDE_DD, dict(p, f=bx.rates(p, idx)[0]), x, idx)


def forward_line(name: str, r: Rule, dd: float, p: dict, x: dict, idx: pd.DatetimeIndex) -> None:
    q = idx >= FWD
    t0 = int(np.flatnonzero(idx == FULL[1])[0])
    sm = simulate(p, x, r, t0)
    mk = simulate(p, x, replace(r, cost=0.0), t0, market=True)
    S, M = pd.Series(sm["net"], index=idx)[q], pd.Series(mk["net"], index=idx)[q]
    st, (a, b) = stats(S), alpha(S, M)
    f0 = int(np.flatnonzero(q)[0]) - r.hold                 # плацебо стартует за неделю
    fake = np.array([simulate(p, x, r, f0, rng=np.random.default_rng(i))["net"][q].sum()
                     for i in range(FWD_REPS)])
    print(f"{name}, {FWD:%d.%m.%Y} … {tb.D1:%d.%m.%Y}: {fmt(st)}")
    print(f"  цена {sm['price'][q].sum():+.1%}, фандинг {sm['fund'][q].sum():+.1%}, издержки "
          f"{-sm['cost'][q].sum():+.1%}; рынок {stats(M)['total']:+.1%}; альфа {a:+.1%} в год, "
          f"бета {b:+.2f}")
    print(f"  лучше перемешанных: {(S.sum() > fake).mean():.0%} (для «живо» нужно 90%)")
    by = pd.Series(sm["coin"][:, q].sum(1), index=p["names"]).sort_values()
    print("  худшие: " + ", ".join(f"{k[:-4]} {v:+.1%}" for k, v in by.head(4).items())
          + "; лучшие: " + ", ".join(f"{k[:-4]} {v:+.1%}" for k, v in by.tail(4)[::-1].items()))
    for ym, v in S.groupby(S.index.strftime("%Y-%m")):
        print(f"  {ym}: {stats(v)['total']:+.1%}")
    print(f"  ДОСРОЧНО ЗАКРЫТЬ: просадка дошла до {dd:.0%}" if st["dd"] >= dd else
          f"  просадка {st['dd']:.1%} при пороге {dd:.0%} — продолжаем")


def selftest() -> None:
    # 1. Доли при равных ставках.
    lo, hi = sides(np.array([3.0, 1, 1, 1, 0]), 2)
    third = [1 / 3] * 3
    assert np.allclose(lo, [0, *third, 1]) and np.allclose(hi, [1, *third, 0])
    lo, hi = sides(np.full(6, 0.0003), 2)
    assert np.allclose(lo, hi), "все ставки равны — позиции гасятся"
    # 2. Знаки и учёт на игрушечном рынке: цена стоит, ставка разная → весь доход = фандинг.
    n, T = 40, 260
    rng = np.random.default_rng(1)
    f = np.tile(np.linspace(-0.002, 0.002, n)[:, None], (1, T))
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.02, (n, T)), axis=1))
    o = np.hstack([c[:, :1], c[:, :-1]])
    qv = np.tile(np.linspace(9e8, 1e8, n)[:, None], (1, T))
    p = dict(names=[f"C{i}USDT" for i in range(n)], o=o, c=c, f=f, qv=qv)
    s = simulate(p, features(p), RULE, 120)
    assert s["fund"][130:].min() > 0, "лонг низкой и шорт высокой ставки обязан получать фандинг"
    # 3. Сквиз: монета утраивается за неделю. Ценовой результат части за удержание обязан быть
    #    Σ вес × (цена выхода / цена входа − 1), а не суммой дневных процентов.
    t, j = 190, RULE.top - 1                              # j — самая высокая ставка в корзине
    o[j, t:t + 8] = o[j, t] * np.linspace(1, 3, 8)
    c[j, t:t + 7] = o[j, t + 1:t + 8]
    x = features(p)
    s = simulate(p, x, RULE, 120)
    w = weights(p, x, t, RULE)[0]
    assert w[j] < 0 and w[0] > 0, "высокая ставка — шорт, низкая — лонг"
    want = (w * (o[:, t + 7] / o[:, t] - 1)).sum()
    assert math.isclose(s["price_parts"][(t - 120) % 7, t:t + 7].sum(), want, rel_tol=1e-9)
    # 4. Лукахед: будущее не меняет веса и прошлый ряд.
    idx = pd.date_range(D0, D1, freq="D")
    names = [f"{a}USDT" for a in "BTC ETH LTC XRP LINK ADA DOT DOGE SOL BNB".split()]
    a = panel(idx, names)
    b = {k: (v.copy() if isinstance(v, np.ndarray) else v) for k, v in a.items()}
    t = 1600
    g = np.linspace(0.3, 3, len(idx) - t)
    for k in ("o", "c", "qv"):
        b[k][:, t:] = b[k][:, t:] * g
    b["f"][:, t:] = -b["f"][:, t:]
    r = replace(RULE, top=10, side=3)
    xa, xb = features(a), features(b)
    for u in (t - 1, t):
        assert np.allclose(weights(a, xa, u, r)[0], weights(b, xb, u, r)[0]), "лукахед: веса"
    sa, sb = simulate(a, xa, r, 400), simulate(b, xb, r, 400)
    assert np.allclose(sa["net"][:t - 1], sb["net"][:t - 1]), "лукахед: ряд"
    print("самопроверка — OK")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("forward")
    sub.add_parser("selftest")
    a = ap.parse_args()
    {"run": cmd_run, "forward": cmd_forward, "selftest": lambda _a: selftest()}[a.cmd](a)


if __name__ == "__main__":
    main()
