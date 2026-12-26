"""Замер №45: тренд №24/№31 на золоте, серебре, нефти и индексах вместе с BTC и ETH
(docs/measurements/2026-12-26-trend-macro.md).

  export DATA_ROOT="/Users/mac/bot ctypto/data"
  .venv/bin/python -m scripts.measure_trend_macro fetch
  .venv/bin/python -m scripts.measure_trend_macro selftest
  .venv/bin/python -m scripts.measure_trend_macro run

На криптобиржах теперь есть бессрочные контракты на золото, серебро, нефть и индексы. Их история
короткая, поэтому сигнал считаем по фондам на те же активы: Yahoo, дневные цены с дивидендами.
Сигнал и размер — код №24 (exposure) и №31 (sizes) без правок.
"""
from __future__ import annotations

import argparse
import json
import math
import time
import urllib.request
from http.client import HTTPException

import numpy as np
import pandas as pd

from scripts import measure_trend_btceth as t24
from scripts.measure_trend_basket import VOL_CAP, VOL_T, sizes
from scripts.measure_trend_btceth import FEE, SLIP, exposure, fmt, stats

MACRO = {"GLD": "золото", "SLV": "серебро", "USO": "нефть", "QQQ": "Nasdaq 100", "SPY": "S&P 500"}
OTHER = {"CPER": "медь", "EWJ": "Япония", "FXI": "Китай", "TLT": "облигации США"}
CRYPTO = ("BTC", "ETH")
RATE, COST_M, COST_C = 0.06, 0.001, FEE + SLIP       # лонг платит 6% в год; издержки на сторону
END = pd.Timestamp("2026-11-10")                      # конец дневных свечей №24
BLOCKS = (("2008–2012", "2008-01-01", "2012-12-31"), ("2013–2017", "2013-01-01", "2017-12-31"),
          ("2018–2022", "2018-01-01", "2022-12-31"), ("2023–11.2026", "2023-01-01", "2026-11-10"))
BOOK = (("2017-06…2020", "2017-06-01", "2020-12-31"), ("2021–2022", "2021-01-01", "2022-12-31"),
        ("2023–2024", "2023-01-01", "2024-12-31"), ("2025–11.2026", "2025-01-01", "2026-11-10"))
URL = ("https://query1.finance.yahoo.com/v8/finance/chart/{t}?period1=946684800&period2=1798200000"
       "&interval=1d&events=div%2Csplit")


def path(t: str):
    p = t24.root().parent / "trend45"
    p.mkdir(exist_ok=True)
    return p / f"{t}.json"


def cmd_fetch(_a) -> None:
    for t in [*MACRO, *OTHER]:
        for k in range(4 if not path(t).exists() else 0):
            time.sleep(2 + 5 * k)
            q = urllib.request.Request(URL.format(t=t), headers={"User-Agent": "Mozilla/5.0"})
            try:
                with urllib.request.urlopen(q, timeout=60) as r:
                    path(t).write_bytes(r.read())
                break
            except (OSError, HTTPException) as e:
                print(f"{t}: {type(e).__name__}, ещё раз")
        d = fund(t)
        print(f"{t}: дней {len(d)}, {d.index[0].date()} … {d.index[-1].date()}")


def fund(t: str) -> pd.DataFrame:
    """Открытие и закрытие с учётом дивидендов и дроблений, по торговым дням."""
    r = json.loads(path(t).read_text())["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    d = pd.DataFrame(dict(open=q["open"], close=q["close"],
                          adj=r["indicators"]["adjclose"][0]["adjclose"]),
                     index=pd.to_datetime(r["timestamp"], unit="s").normalize()).dropna()
    k = d["adj"] / d["close"]
    return pd.DataFrame(dict(open=d["open"] * k, close=d["adj"]))[~d.index.duplicated()][:END]


def coin(c: str) -> pd.DataFrame:
    d = t24.load(c)
    f = t24.funding_day(c, d.index)
    return d.assign(fund=f)[["open", "close", "fund"]].tz_localize(None)[:END]


def series(d: pd.DataFrame, cost: float, year: int, const: float | None = None) -> pd.DataFrame:
    """Дневной результат одного актива на весь капитал: r — итог, p — доля включённых окон,
    q — размер. Решение по закрытию t−1, исполнение по открытию t. const — «без сигнала»."""
    c, o = d["close"].to_numpy(), d["open"].to_numpy()
    p = exposure(c)[0] if const is None else np.full(len(c), const)
    vol = (d["close"].pct_change().rolling(90).std() * math.sqrt(year)).shift(1).to_numpy()
    w = np.where(vol > 0, np.minimum(VOL_T / vol, VOL_CAP), 0.0)
    q = sizes(p, w)
    r = np.append(o[1:] / o[:-1] - 1, c[-1] / o[-1] - 1)
    gap = np.append(np.diff(d.index.to_numpy()) / np.timedelta64(1, "D"), 1.0)
    pay = d["fund"].to_numpy() if "fund" in d else RATE / 365 * gap
    return pd.DataFrame(dict(r=q * (r - pay) - np.abs(np.diff(q, prepend=0.0)) * cost, p=p, q=q),
                        index=d.index)


def book(parts: list[pd.Series], idx: pd.DatetimeIndex) -> pd.Series:
    """Активы поровну; у фондов в выходные ноль."""
    return pd.concat(parts, axis=1, sort=True).reindex(idx).fillna(0.0).mean(axis=1)


def ci(s: pd.Series, lo: float = 2.5) -> tuple[float, float]:
    """95% ДИ среднего в год, месяцы целиком."""
    g = [x.to_numpy() for _, x in s.groupby(s.index.strftime("%Y-%m"))]
    rng = np.random.default_rng(45)
    m = [np.concatenate([g[i] for i in rng.integers(0, len(g), len(g))]).mean() * 365
         for _ in range(4000)]
    return float(np.percentile(m, lo)), float(np.percentile(m, 100 - lo))


def cut(s: pd.Series, a: str, b: str) -> pd.Series:
    return s[(s.index >= a) & (s.index <= b)]


def cmd_run(_a) -> None:
    idx = pd.date_range(BLOCKS[0][1], END, freq="D")
    a0, b0, z = BLOCKS[0][1], BOOK[0][1], str(END.date())
    raw = {t: (fund(t), COST_M, 252) for t in MACRO} | {c: (coin(c), COST_C, 365) for c in CRYPTO}
    one = {t: series(*v) for t, v in raw.items()}

    def flat(names, start):                     # та же средняя доля окон, но без сигнала
        return book([series(*raw[t], const=cut(one[t]["p"], start, z).mean())["r"]
                     for t in names], idx)

    def hold(names):                            # держание поровну, без плеча и сигнала
        out = []
        for t in names:
            d = raw[t][0]
            r = d["open"].shift(-1) / d["open"] - 1
            out.append(r - (d["fund"] if "fund" in d else RATE / 252))
        return book(out, idx)

    M, C, B = (book([one[t]["r"] for t in x], idx) for x in (MACRO, CRYPTO, raw))
    MF, BF, H = flat(MACRO, a0), flat(raw, b0), hold(MACRO)
    print("== Пять активов без крипты")
    res = {}
    for nm, a, b in (*BLOCKS, ("вся история", a0, z)):
        res[nm] = stats(cut(M, a, b))
        print(f"  {nm:13s} {fmt(res[nm])}")
        print(f"    без сигнала {fmt(stats(cut(MF, a, b)))}")
        print(f"    держание    {fmt(stats(cut(H, a, b)))}")
    lo, hi = ci(M)
    print(f"  среднее {M.mean() * 365:+.1%} в год [95% ДИ {lo:+.1%}; {hi:+.1%}]; тайминг "
          f"{(M - MF).mean() * 365:+.1%} в год")
    for t, n in MACRO.items():
        print(f"  {n:11s} {fmt(stats(cut(one[t]['r'].reindex(idx).fillna(0), a0, z)))}")
    print("\n== Книга из семи: то же плюс BTC и ETH")
    rb = {}
    for nm, a, b in (*BOOK, ("вся история", b0, z)):
        rb[nm] = (stats(cut(B, a, b)), stats(cut(C, a, b)))
        print(f"  {nm:13s} {fmt(rb[nm][0])}")
        print(f"    только BTC и ETH {fmt(rb[nm][1])}")
        print(f"    без сигнала      {fmt(stats(cut(BF, a, b)))}")
    B1 = cut(B, b0, z)
    lo2, hi2 = ci(B1)
    print(f"  среднее {B1.mean() * 365:+.1%} в год [95% ДИ {lo2:+.1%}; {hi2:+.1%}]; связь крипты и "
          f"остального {cut(C, b0, z).corr(cut(M, b0, z)):+.2f}; худший день {B1.min():+.1%}")
    print("  по годам: " + ", ".join(f"{y} {stats(g)['total']:+.1%}"
                                     for y, g in B1.groupby(B1.index.year)))
    m, mf, last = res["вся история"], stats(cut(MF, a0, z)), res[BLOCKS[-1][0]]
    f, fc = rb["вся история"]
    n, nc = rb[BOOK[-1][0]]
    crit = {
        "1 без крипты: вся история > 0, граница 95% ДИ > 0": m["total"] > 0 and lo > 0,
        "2 без крипты: плюс в трёх участках из четырёх и в последнем":
            sum(res[x[0]]["total"] > 0 for x in BLOCKS) >= 3 and last["total"] > 0,
        "3 без крипты: Шарп выше и просадка меньше, чем без сигнала":
            m["sharpe"] > mf["sharpe"] and m["dd"] < mf["dd"],
        "4 книга: Шарп ≥ 1 и выше, чем у BTC и ETH":
            f["sharpe"] >= 1 and f["sharpe"] > fc["sharpe"],
        "5 книга с 2025 года: итог > 0 и Шарп выше, чем у BTC и ETH":
            n["total"] > 0 and n["sharpe"] > nc["sharpe"],
    }
    print()
    for k, ok in crit.items():
        print(f"  {'✓' if ok else '✗'} {k}")
    print("ИТОГ:", "КАНДИДАТ" if all(crit.values()) else "не кандидат")
    print("\n== Описательно")
    other = book([series(fund(t), COST_M, 252)["r"] for t in OTHER], idx)
    print(f"  другие активы (медь, Япония, Китай, облигации) с 2013: "
          f"{fmt(stats(cut(other, '2013-01-01', z)))}")
    X2 = book([series(v[0], 2 * v[1], v[2])["r"] for v in raw.values()], idx)
    print(f"  книга, издержки вдвое выше: {fmt(stats(cut(X2, b0, z)))}")
    pd.DataFrame(dict(macro=M, crypto=C, book=B)).to_pickle(path("x").parent / "series.pkl")


def selftest() -> None:
    d = fund("GLD")
    x = series(d, COST_M, 252)
    k = len(d) // 2
    d2 = d.copy()
    d2.iloc[k + 1:] *= np.linspace(0.5, 2, len(d) - k - 1)[:, None]
    y = series(d2, COST_M, 252)
    assert np.allclose(x["q"][:k + 2], y["q"][:k + 2]), "размер видит будущее"
    up = pd.DataFrame(dict(open=np.exp(np.arange(900) * 0.001), close=np.exp(np.arange(900) * 0.001
                      + np.tile([0.004, -0.004], 450))), index=pd.date_range("2020", periods=900))
    s = series(up, 0.0, 365)
    assert s["p"].iloc[-1] == 1 and s["r"].iloc[-200:].mean() > 0, "ровный рост — все окна в лонге"
    print("самопроверка — OK")


def main() -> None:
    cmds = {"fetch": cmd_fetch, "selftest": lambda _a: selftest(), "run": cmd_run}
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("cmd", choices=cmds)
    a = ap.parse_args()
    cmds[a.cmd](a)


if __name__ == "__main__":
    main()
