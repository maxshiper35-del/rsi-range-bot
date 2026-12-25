"""Замер №41: шорт после «корейского пампа» — монету за сутки разогнал в основном Upbit
(docs/measurements/2026-12-25-korea-pump.md).

  export DATA_ROOT="/Users/mac/bot ctypto/data"
  .venv/bin/python -m scripts.measure_korea_pump fetch
  .venv/bin/python -m scripts.measure_korea_pump selftest
  .venv/bin/python -m scripts.measure_korea_pump run

fetch — дневные свечи Upbit к воне по всем монетам, у которых когда-либо был перп Binance, затем
        часовые свечи и фандинг перпов вокруг событий.
run   — шорт в 01:00 UTC после суток пампа, 7 дней, стоп +30%; семь пунктов критерия.
"""
from __future__ import annotations

import argparse
import csv
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace

import numpy as np
import pandas as pd

from scripts import measure_delist_short as d
from scripts import measure_upbit_listing as u
from scripts.binance_metrics_fetch import root as bm_root
from scripts.binance_metrics_fetch import run_calls
from scripts.measure_listing_short import jobs_for, load_funding
from scripts.measure_monitoring_tag import load_live
from scripts.measure_unlock_short import Market, ci, daily
from scripts.measure_venue_listing import get, perp_of, vroot

UP = "https://api.upbit.com/v1"
FIRST, LO, HI = "2020-10-01", pd.Timestamp("2021-01-01"), pd.Timestamp("2026-11-20")
DAY, OLD = pd.Timedelta(days=1), 31
SHORT = u.Trade(-1, u.HOUR, 7 * DAY, 0.30, (60, 8), strict=False)
PARTS = {"2021–2022": (2021, 2022), "2023–2024": (2023, 2024), "2025–2026": (2025, 2026)}


@dataclass(frozen=True)
class Pump:
    up: float = 0.15
    share: float = 0.30           # оборот Upbit к обороту перпа Binance
    jump: float = 3.0             # оборот к медиане 30 дней
    world: bool = False           # контроль: Upbit почти не участвует, всплеск на Binance


KOREA, WORLD = Pump(), Pump(share=0.15, world=True)


def fetch_market(m: str) -> str:
    """Дневные свечи пары к воне, сутки UTC: дата, OHLC, оборот в вонах."""
    p = vroot() / "upbit_1d" / f"{m}.csv"
    if p.exists():
        return "есть"
    rows, to = {}, None
    while True:
        time.sleep(0.3)
        x = get(f"{UP}/candles/days?market={m}&count=200" + (f"&to={to}" if to else ""))
        for c in x or []:
            rows[c["candle_date_time_utc"][:10]] = [c["opening_price"], c["high_price"],
                                                    c["low_price"], c["trade_price"],
                                                    c["candle_acc_trade_price"]]
        if not x or len(x) < 200 or min(rows) < FIRST:
            break
        to = min(rows) + "T00:00:00"
    p.parent.mkdir(exist_ok=True)
    with p.open("w", newline="") as f:
        csv.writer(f).writerows([a, *v] for a, v in sorted(rows.items()))
    return "скачан"


def upbit_day(tk: str, idx: pd.DatetimeIndex) -> pd.DataFrame | None:
    p = vroot() / "upbit_1d" / f"KRW-{tk}.csv"
    if not p.exists():
        return None
    x = pd.read_csv(p, header=None, index_col=0, parse_dates=True)
    return x[[4, 5]].set_axis(["c", "krw"], axis=1).reindex(idx)


def features(k: pd.DataFrame, qv: pd.Series, fx: pd.Series) -> pd.DataFrame:
    """Всё, что известно в полночь после суток: рост, оборот Upbit и Binance, их скачки."""
    usd = k["krw"] / fx

    def jump(v: pd.Series) -> pd.Series:
        return v / v.shift(1).rolling(30, min_periods=15).median()

    old = (k["c"].notna().cumsum() >= OLD) & (qv.notna().cumsum() >= OLD)
    return pd.DataFrame(dict(up=k["c"] / k["c"].shift(1) - 1, share=usd / qv, kj=jump(usd),
                             bj=jump(qv)))[old]


def panel() -> pd.DataFrame:
    idx = pd.date_range(FIRST, HI)
    btc = daily("BTCUSDT")["o"].reindex(idx + DAY).to_numpy()   # закрытие суток = открытие новых
    fx = upbit_day("BTC", idx)["c"] / btc
    syms = {q.stem for q in (bm_root() / "index").glob("*.txt")}
    out = []
    for f in sorted((vroot() / "upbit_1d").glob("KRW-*.csv")):
        tk = f.stem[4:]
        s = perp_of(tk, syms)
        if s and len(q := daily(s)) >= OLD:
            x = features(upbit_day(tk, idx), q["qv"].reindex(idx), fx)
            out.append(x.assign(token=tk, sym=s))
    a = pd.concat(out)
    return a[a.index >= LO].sort_index(kind="stable")


def events(a: pd.DataFrame, r: Pump) -> list[dict]:
    """t0 — полночь после суток пампа; та же монета снова не раньше чем через 8 дней."""
    m = (a["up"] >= r.up) & ((a["share"] < r.share) & (a["bj"] >= r.jump) if r.world else
                             (a["share"] >= r.share) & (a["kj"] >= r.jump))
    out, last = [], {}
    for day, x in a[m].iterrows():
        if day - last.get(x["sym"], LO - 99 * DAY) <= 8 * DAY:
            continue
        last[x["sym"]] = day
        t0 = (day + DAY).tz_localize("UTC")
        out.append(dict(ann=t0.tz_localize(None).to_period("W").start_time, t0=t0,
                        token=x["token"], sym=x["sym"], up=x["up"], share=x["share"]))
    return out


def cmd_fetch(_a) -> None:
    syms = {q.stem for q in (bm_root() / "index").glob("*.txt")}
    mk = [m["market"] for m in get(f"{UP}/market/all") if m["market"].startswith("KRW-")]
    mk = [m for m in mk if perp_of(m[4:], syms)]
    with ThreadPoolExecutor(6) as ex:
        for k, _ in enumerate(ex.map(fetch_market, mk), 1):
            if k % 50 == 0 or k == len(mk):
                print(f"upbit: {k}/{len(mk)} {time.strftime('%H:%M:%S')}", flush=True)
    a, need = panel(), {}
    for e in events(a, replace(KOREA, up=0.10, share=0.20)) + events(a, WORLD):
        need.setdefault(e["sym"], set()).update(u.months_of(e))
        for s in d.BASKET:
            need.setdefault(s, set()).update(d.months(e["t0"], e["t0"] + 16 * DAY))
    calls = []
    for s, ms in sorted(need.items()):
        calls += jobs_for(s, sorted(ms))
    run_calls(calls)


class Prices:
    """Часовые свечи и фандинг перпов; каждая монета читается один раз."""

    def __init__(self) -> None:
        self.months = list(pd.period_range("2020-10", HI, freq="M").strftime("%Y-%m"))
        self.got: dict[str, tuple] = {}

    def __call__(self, s: str) -> tuple | None:
        if s not in self.got:
            px = load_live(s, self.months)
            self.got[s] = (px, load_funding(s, self.months)) if px is not None else None
        return self.got[s]


def trades(ev: list[dict], px: Prices, tr: u.Trade, full: bool = False) -> pd.DataFrame:
    bk = {s: px(s) for s in d.BASKET} if full else {}
    data = [(e, x[0], x[0], x[1]) for e in ev if (x := px(e["sym"])) is not None]
    return u.build(tr, data, bk, full=full)


def versus(mk: Market, e: dict, near: set[str]) -> float:
    """Шорт монеты минус шорт похожих по обороту за сутки до пампа: 7 дней с полуночи, без стопа."""
    a = e["t0"].tz_localize(None)
    b, q = a + 7 * DAY, mk.qv.loc[a - 2 * DAY]
    if b > mk.o.index[-1] or not q.get(e["sym"], 0) > 0:
        return np.nan
    v = q[e["sym"]]
    pool = [s for s in q.index[(q >= v / 2) & (q <= v * 2)] if s not in near]
    return float(mk.raw(a, b, [e["sym"]])[e["sym"]] - mk.raw(a, b, pool).mean()) if pool else np.nan


def line(name: str, t: pd.DataFrame) -> None:
    lo, hi = ci(t["net"], t["ann"], 2.5)
    print(f"  {name:34s} n {len(t):4d}, net {t['net'].mean():+.2%} [{lo:+.2%}; {hi:+.2%}], медиана "
          f"{t['net'].median():+.2%}, стопов {(t['how'] == 'стоп').mean():.0%}")


def cmd_run(_a) -> None:
    a, px, mk = panel(), Prices(), Market()
    ev, wo = events(a, KOREA), events(a, WORLD)
    t = trades(ev, px, SHORT, full=True)
    w = trades(wo, px, SHORT)
    near = {e["t0"]: {x["sym"] for x in ev + wo if abs((x["t0"] - e["t0"]).days) <= 8} for e in ev}
    t["ex"] = [versus(mk, e, near[e["t0"]]) for e in t.to_dict("records")]
    lo, hi = ci(t["net"], t["ann"], 2.5)
    xl, xh = ci(t["ex"], t["ann"])
    st = t["how"] == "стоп"
    wo5 = t.drop(t["net"].nlargest(5).index)["net"].mean()
    by = {k: t.loc[t["t0"].dt.year.between(*v), "net"].mean() for k, v in PARTS.items()}
    print(f"событий {len(ev)}, сделок {len(t)}, монет {t['sym'].nunique()}, недель "
          f"{t['ann'].nunique()}; рост за сутки: медиана {t['up'].median():+.0%}, доля Upbit "
          f"{t['share'].median():.0%}")
    print(f"  net {t['net'].mean():+.2%} на сделку [95% ДИ {lo:+.2%}; {hi:+.2%}], медиана "
          f"{t['net'].median():+.2%}, в плюсе {(t['net'] > 0).mean():.0%}")
    print(f"  цена {t['gross'].mean():+.2%}, фандинг {t['fund'].mean():+.2%}; стоп в "
          f"{int(st.sum())} ({st.mean():.0%}), худшая {t['net'].min():+.1%}")
    print(f"  против похожих по обороту {t['ex'].mean():+.2%} [90% ДИ {xl:+.2%}; {xh:+.2%}]; "
          f"плацебо «та же монета» {t['plac'].mean():+.2%}; рынок {t['mkt'].mean():+.2%}")
    line("контроль: мировой памп", w)
    crit = {
        "1 net > 0 и нижняя граница 95% ДИ > 0": t["net"].mean() > 0 and lo > 0,
        "2 против похожих > 0, граница 90% ДИ > 0": t["ex"].mean() > 0 and xl > 0,
        "3 лучше шорта после мирового пампа": t["net"].mean() > w["net"].mean(),
        "4 без 5 лучших > 0": wo5 > 0,
        "5 каждая часть истории > 0": min(by.values()) > 0,
        "6 худшая сделка не хуже −60%": t["net"].min() >= -0.60,
        "7 net не меньше +1%": t["net"].mean() >= 0.01,
    }
    for k, v in crit.items():
        print(f"  {'✓' if v else '✗'} {k}")
    print(f"ИТОГ: {'КАНДИДАТ' if all(crit.values()) else 'не кандидат'}")

    print("\n== По годам")
    for k, g in t.groupby(t["t0"].dt.year):
        print(f"  {k}: n {len(g)}, net {g['net'].mean():+.2%}, медиана {g['net'].median():+.2%}, "
              f"против похожих {g['ex'].mean():+.2%}; мировой памп "
              f"{w.loc[w['t0'].dt.year == k, 'net'].mean():+.2%} ({(w['t0'].dt.year == k).sum()})")
    print("\n== Описательно, не критерий")
    for up in (0.10, 0.20):
        line(f"рост от {up:.0%}", trades(events(a, replace(KOREA, up=up)), px, SHORT))
    for sh in (0.20, 0.50):
        line(f"доля Upbit от {sh:.0%}", trades(events(a, replace(KOREA, share=sh)), px, SHORT))
    for n in (1, 3, 14):
        line(f"удержание {n} дн", trades(ev, px, replace(SHORT, hold=n * DAY)))
    line("вход через сутки", trades(ev, px, replace(SHORT, delay=25 * u.HOUR)))
    t.to_pickle(vroot() / "trades_korea.pkl")


def selftest() -> None:
    idx = pd.date_range("2024-01-01", periods=80)
    k = pd.DataFrame(dict(c=100.0, krw=1.4e10), index=idx)
    qv, fx = pd.Series(1e8, index=idx), pd.Series(1400.0, index=idx)
    k.loc[idx[50]:, "c"] = 120.0
    k.loc[idx[50], "krw"] = 7e10                          # $50 млн против 100 на Binance, 5 обычных
    x = features(k, qv, fx).assign(token="AAA", sym="AAAUSDT")
    ev = events(x, KOREA)
    assert len(ev) == 1 and ev[0]["t0"] == pd.Timestamp(idx[51], tz="UTC"), "вход после суток пампа"
    assert abs(ev[0]["up"] - 0.20) < 1e-9 and abs(ev[0]["share"] - 0.5) < 1e-9
    assert not events(x, WORLD), "корейский памп в контроль не попадает"
    k2 = k.copy()
    k2.loc[idx[51]:, ["c", "krw"]] *= 3                   # будущее не меняет признаки прошлого
    y = features(k2, qv, fx)
    assert np.allclose(x.loc[:idx[50], ["up", "share", "kj", "bj"]], y.loc[:idx[50]]), "лукахед"
    k.loc[idx[55]:, "c"] = 150.0
    k.loc[idx[55], "krw"] = 7e10
    x = features(k, qv, fx).assign(token="AAA", sym="AAAUSDT")
    assert len(events(x, KOREA)) == 1, "вторая волна через 5 дней — та же сделка"
    print("самопроверка — OK")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    cmds = {"fetch": cmd_fetch, "run": cmd_run, "selftest": lambda _a: selftest()}
    for c in cmds:
        sub.add_parser(c)
    a = ap.parse_args()
    cmds[a.cmd](a)


if __name__ == "__main__":
    main()
