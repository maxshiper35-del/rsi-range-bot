"""Замер №35: шорт перпа после метки Binance Monitoring Tag
(docs/measurements/2026-12-25-monitoring-tag-short.md).

  export DATA_ROOT="/Users/mac/bot ctypto/data"
  .venv/bin/python -m scripts.measure_monitoring_tag fetch
  .venv/bin/python -m scripts.measure_monitoring_tag selftest
  .venv/bin/python -m scripts.measure_monitoring_tag run

fetch — часовые свечи и фандинг за [−242; +92] суток вокруг метки и корзины №27 за весь период.
run   — шорт через ≥60 минут после публикации, стоп +30%, 60 дней; плацебо, рынок, семь пунктов.
        Минутные свечи дня стопа докачиваются по ходу.
"""
from __future__ import annotations

import argparse
import json
import math

import numpy as np
import pandas as pd

from scripts import measure_delist_short as d
from scripts.binance_metrics_fetch import HOST, fetch, run_calls
from scripts.binance_metrics_fetch import root as bm_root
from scripts.measure_event_facts import FEED, delists, tags
from scripts.measure_listing_short import TAKER, jobs_for, kfile, load_funding

HOLD, STOP, SLIP = 60, 0.30, d.SLIP_THIN
PLAC_FROM, PLAC_TO, PLAC_MIN = 240, 61, 30
DATA_END = pd.Timestamp("2026-12-01", tz="UTC")
DAY = pd.Timedelta(days=1)


def events() -> list[dict]:
    feed = json.loads((d.droot() / FEED).read_text())
    syms = {p.stem for p in (bm_root() / "index").glob("*.txt")}
    dl, out = delists(feed), []
    for tk, t in tags(feed):
        s = next((x for x in (f"{tk}USDT", f"1000{tk}USDT", f"1000000{tk}USDT", f"1M{tk}USDT")
                  if x in syms), None)
        if s:
            nxt = min((x for x in dl.get(tk, []) if x > t), default=pd.NaT)
            out.append(dict(ann=t, t0=t, token=tk, sym=s, t_dl=nxt))
    return out


def months_of(e: dict) -> list[str]:
    a, b = e["t0"] - (PLAC_FROM + 2) * DAY, min(e["t0"] + 92 * DAY, DATA_END - DAY)
    return d.months(a, b)


def basket_months(ev: list[dict]) -> list[str]:
    return d.months(min(e["t0"] for e in ev) - DAY, DATA_END - DAY)


def cmd_fetch(_a) -> None:
    ev = events()
    need: dict[str, set] = {}
    for e in ev:
        need.setdefault(e["sym"], set()).update(months_of(e))
    for s in d.BASKET:
        need.setdefault(s, set()).update(basket_months(ev))
    calls = []
    for s, ms in sorted(need.items()):
        calls += jobs_for(s, sorted(ms))
    run_calls(calls)


def load_live(s: str, months: list[str]) -> pd.DataFrame | None:
    """Часовые свечи только с оборотом: плоские свечи закрытого перпа — не рынок."""
    parts = []
    for ym in months:
        p = kfile(s, ym)
        if p.exists():
            x = pd.read_csv(p, header=None, usecols=range(6),
                            names=["t", "open", "high", "low", "close", "vol"])
            parts.append(x[pd.to_numeric(x["t"], errors="coerce").notna()].astype(float))
    if not parts:
        return None
    x = pd.concat(parts).drop_duplicates("t").sort_values("t")
    x["t"] = pd.to_datetime(x["t"].astype("int64"), unit="ms", utc=True)
    x = x[x["vol"] > 0].set_index("t")
    return x if len(x) else None


def minute_high(s: str, hour: pd.Timestamp, lvl: float) -> float | None:
    """Максимум первой минуты часа, где цена дошла до уровня стопа."""
    day = hour.strftime("%Y-%m-%d")
    p = bm_root() / "klines_1m_day" / s / f"{s}-1m-{day}.csv"
    fetch(f"{HOST}/daily/klines/{s}/1m/{s}-1m-{day}.zip", p)
    if not p.exists():
        return None
    x = pd.read_csv(p, header=None, usecols=[0, 2], names=["t", "high"])
    x = x[pd.to_numeric(x["t"], errors="coerce").notna()].astype(float)
    t = pd.to_datetime(x["t"].astype("int64"), unit="ms", utc=True)
    q = x["high"][((t >= hour) & (t < hour + pd.Timedelta(hours=1)) & (x["high"] >= lvl)).to_numpy()]  # noqa: E501
    return float(q.iloc[0]) if len(q) else None


def short(px: pd.DataFrame, fund: pd.Series, t_in: pd.Timestamp, hold: int, slip: float,
          stop: float | None, sym: str | None = None) -> dict | None:
    """Шорт с открытия часа t_in на hold суток. Со sym стоп исполняется по максимуму минуты
    срабатывания (строго), без него — уровень или открытие часа, плюс 1%, как в №27."""
    t_out = t_in + hold * DAY
    i = px.index.searchsorted(t_in)
    if i >= len(px) or px.index[i] - t_in > pd.Timedelta(hours=3):
        return None
    j = px.index.searchsorted(t_out)
    w = px.iloc[i:j]
    if not len(w):
        return None
    # Перерыв в торгах больше суток — перп закрыт, позиция закрыта вместе с ним. Новый перп той же
    # монеты (AERGO, апрель 2025) к этой сделке не относится.
    gap = np.flatnonzero(np.diff(w.index.to_numpy()) > np.timedelta64(24, "h"))
    if len(gap):
        w = w.iloc[:gap[0] + 1]
    cut = bool(len(gap)) or t_out - w.index[-1] > DAY
    entry = w["open"].iloc[0]
    end_t, how = None, ""
    if stop is not None:
        lvl = entry * (1 + stop)
        hit = np.flatnonzero(w["high"].to_numpy() >= lvl)
        if len(hit):
            end_t, how = w.index[hit[0]], "стоп"
            bar = w.iloc[hit[0]]
            if sym is not None:
                x = minute_high(sym, end_t, lvl)
                exit_px = x if x is not None else bar["high"]
            else:
                exit_px = max(bar["open"], lvl) * 1.01
    if end_t is None:
        if not cut and j < len(px) and px.index[j] - t_out <= pd.Timedelta(hours=3):
            end_t, exit_px, how = px.index[j], px["open"].iloc[j], "время"
        else:
            end_t, exit_px, how = w.index[-1], w["close"].iloc[-1], "перп закрыт"
    f = fund.loc[(fund.index > t_in) & (fund.index <= end_t)]
    fr = 0.0
    if len(f):
        pf = px["close"].reindex(f.index.floor("h"), method="ffill").to_numpy()
        fr = float(np.nansum(f.to_numpy() * pf / entry))
    gross = 1 - exit_px / entry
    return dict(net=gross + fr - 2 * (TAKER + slip), gross=gross, fund=fr, how=how, t_exit=end_t)


def build(hold: int = HOLD, stop: float | None = STOP, delay: int = 1, full: bool = True) -> pd.DataFrame:  # noqa: E501
    ev = events()
    bms = basket_months(ev)
    bk = {}
    if full:
        for s in d.BASKET:
            px = load_live(s, bms)
            if px is not None:
                bk[s] = (px, load_funding(s, bms))
    rows = []
    for e in ev:
        t_in = (e["t0"] + pd.Timedelta(hours=delay)).ceil("h")
        if t_in + hold * DAY > DATA_END:
            continue
        ms = months_of(e)
        px = load_live(e["sym"], ms)
        if px is None:
            continue
        a = px["vol"].groupby(px.index.floor("D")).sum()
        day = e["t0"].floor("D")
        if any(a.get(day + k * DAY, 0) <= 0 for k in (-1, 0, 1)):
            continue
        fu = load_funding(e["sym"], ms)
        r = short(px, fu, t_in, hold, SLIP, stop, e["sym"])
        if r is None:
            continue
        row = dict(e, t_in=t_in, **r)
        if full:
            v = [short(px, fu, t_in - k * DAY, hold, SLIP, stop) for k in range(PLAC_TO, PLAC_FROM + 1)]  # noqa: E501
            v = [x["net"] for x in v if x is not None]
            row["plac"] = float(np.mean(v)) if len(v) >= PLAC_MIN else math.nan
            mk = [short(p, f, t_in, hold, d.SLIP_BIG, stop) for p, f in bk.values()]
            row["mkt"] = float(np.mean([x["net"] for x in mk if x is not None]))
        rows.append(row)
    return pd.DataFrame(rows)


def cmd_run(_a) -> None:
    t = build()
    t.to_pickle(d.droot() / "trades_tag.pkl")
    print(f"событий: {len(t)}, объявлений {t['ann'].nunique()}, "
          f"{t['t0'].min():%Y-%m-%d} … {t['t0'].max():%Y-%m-%d}")
    if len(t) < 30:
        print("ИТОГ: мало событий, вывода нет")
        return
    st = t["how"] == "стоп"
    t["ex_m"] = t["net"] - t["mkt"]
    lo, hi = d.cluster_ci(t, "net")
    mlo, mhi = d.cluster_ci(t[t["mkt"].notna()], "ex_m")
    wo5 = t.drop(t["net"].nlargest(5).index)["net"].mean()
    by = t.groupby("ann")["net"].sum()
    share = by.max() / by.sum() if by.sum() > 0 else math.nan
    order = sorted(t["ann"].unique())
    h1, h2 = t[t["ann"].isin(order[:12])], t[t["ann"].isin(order[-12:])]
    ok = t["plac"].notna()
    ex_p = (t.loc[ok, "net"] - t.loc[ok, "plac"]).mean()
    print(f"  net {t['net'].mean():+.2%} на сделку ({t['net'].mean() / STOP:+.2f}R) [90% ДИ кластерами "  # noqa: E501
          f"{lo:+.2%}; {hi:+.2%}], медиана {t['net'].median():+.2%}, в плюсе {(t['net'] > 0).mean():.0%}")  # noqa: E501
    print(f"  цена {t['gross'].mean():+.2%}, фандинг {t['fund'].mean():+.2%}; стоп в {int(st.sum())} из "  # noqa: E501
          f"{len(t)}, средний {t.loc[st, 'net'].mean():+.1%}, худшая сделка {t['net'].min():+.1%}")
    print(f"  плацебо «та же монета» {t['plac'].mean():+.2%} (есть у {int(ok.sum())}), сверх плацебо "  # noqa: E501
          f"{ex_p:+.2%}")
    print(f"  рынок {t['mkt'].mean():+.2%}, сверх рынка {t['ex_m'].mean():+.2%} [{mlo:+.2%}; {mhi:+.2%}]")  # noqa: E501
    print(f"  без 5 лучших {wo5:+.2%}; лучшее объявление {share:.0%} суммы; первые 12 объявлений n "
          f"{len(h1)} {h1['net'].mean():+.2%}, последние 12 n {len(h2)} {h2['net'].mean():+.2%}")
    crit = {
        "1 net > 0 и нижняя граница ДИ > 0": t["net"].mean() > 0 and lo > 0,
        "2 сверх плацебо «та же монета» > 0": ex_p > 0,
        "3 сверх рынка > 0 и граница ДИ > 0": t["ex_m"].mean() > 0 and mlo > 0,
        "4 без 5 лучших net > 0": wo5 > 0,
        "5 лучшее объявление < 30% суммы": share < 0.30,
        "6 net > 0 в обеих половинах": h1["net"].mean() > 0 and h2["net"].mean() > 0,
        "7 худшая сделка не хуже −60%": t["net"].min() >= -0.60,
    }
    for k, v in crit.items():
        print(f"  {'✓' if v else '✗'} {k}")
    print(f"\nИТОГ: {'КАНДИДАТ' if all(crit.values()) else 'не кандидат'}")
    print("\n== Описательно, не критерий")
    in_t = t["t_dl"].notna() & (t["t_dl"] <= t["t_in"] + HOLD * DAY)
    for lab, g in (("делистинг объявлен за 60 дней", t[in_t]), ("не объявлен", t[~in_t])):
        print(f"  {lab}: n {len(g)}, net {g['net'].mean():+.2%}, стопов {(g['how'] == 'стоп').mean():.0%}, "  # noqa: E501
              f"сверх рынка {g['ex_m'].mean():+.2%}")
    for y, g in t.groupby(t["t_in"].dt.year):
        print(f"  {y}: n {len(g)}, net {g['net'].mean():+.2%}, рынок {g['mkt'].mean():+.2%}, сверх рынка "  # noqa: E501
              f"{g['ex_m'].mean():+.2%}, стопов {int((g['how'] == 'стоп').sum())}")
    hrs = (t.loc[st, "t_exit"] - t.loc[st, "t_in"]).dt.total_seconds() / 86400
    print(f"  до стопа: медиана {hrs.median():.0f} дн, в первую неделю {int((hrs <= 7).sum())}")
    for lab, kw in (("30 дней", dict(hold=30)), ("90 дней", dict(hold=90)), ("без стопа", dict(stop=None)),  # noqa: E501
                    ("вход через 6 ч", dict(delay=6)), ("вход через 24 ч", dict(delay=24)),
                    ("вход через 72 ч", dict(delay=72))):
        v = build(full=False, **kw)
        a, b = d.cluster_ci(v, "net")
        print(f"  {lab:16s} n {len(v)}, net {v['net'].mean():+.2%} [{a:+.2%}; {b:+.2%}], медиана "
              f"{v['net'].median():+.2%}")


def selftest() -> None:
    ix = pd.date_range("2025-01-01", periods=24 * 80, freq="h", tz="UTC")
    p = np.linspace(100, 50, len(ix))
    px = pd.DataFrame(dict(open=p, high=p * 1.001, low=p * 0.999, close=p, vol=1.0), index=ix)
    fu = pd.Series(0.0001, index=ix[::8])
    r = short(px, fu, ix[24], 60, 0.001, 0.30)
    want = 1 - p[24 + 1440] / p[24]
    assert r["how"] == "время" and math.isclose(r["gross"], want, rel_tol=1e-9) and r["fund"] > 0
    q = px.copy()
    q.iloc[100, 1] = p[24] * 1.5
    r = short(q, fu, ix[24], 60, 0.001, 0.30)
    assert r["how"] == "стоп" and r["t_exit"] == ix[100] and math.isclose(r["gross"], -(1.3 * 1.01 - 1))  # noqa: E501
    r = short(px.iloc[:500], fu, ix[24], 60, 0.001, 0.30)
    assert r["how"] == "перп закрыт" and r["t_exit"] == ix[499]
    h = pd.concat([px.iloc[:500], px.iloc[700:] * [5, 5, 5, 5, 1]])
    r = short(h, fu, ix[24], 60, 0.001, 0.30)
    assert r["how"] == "перп закрыт" and r["t_exit"] == ix[499], "перерыв в торгах — конец сделки"
    assert short(px.iloc[200:], fu, ix[24], 60, 0.001, 0.30) is None, "нет цены входа — нет сделки"
    print("самопроверка — OK")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c in ("fetch", "run", "selftest"):
        sub.add_parser(c)
    a = ap.parse_args()
    {"fetch": cmd_fetch, "run": cmd_run, "selftest": lambda _a: selftest()}[a.cmd](a)


if __name__ == "__main__":
    main()
