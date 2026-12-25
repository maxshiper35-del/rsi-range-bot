"""Замер №43: правило №28 (шорт через час после объявления, стоп +30%) на объявлениях Binance о
снятии самих фьючерсов (docs/measurements/2026-12-26-futures-delist-short.md).

  export DATA_ROOT="/Users/mac/bot ctypto/data"
  .venv/bin/python -m scripts.measure_futures_delist_short events
  .venv/bin/python -m scripts.measure_futures_delist_short fetch
  .venv/bin/python -m scripts.measure_futures_delist_short run

Сделка, исполнение, плацебо и рынок — код №28 (measure_delist_short_1m), другие только события.
Заголовок «Multiple Perpetual Contracts» монет не называет, тогда они берутся из архива: перпы, что
перестали торговаться в дату из заголовка.
"""
from __future__ import annotations

import argparse
import json
import math
import re

import numpy as np
import pandas as pd

from scripts import measure_delist_short as d
from scripts import measure_delist_short_1m as m
from scripts import measure_spot_listing as sp
from scripts import measure_upbit_listing as u
from scripts.binance_metrics_fetch import root as bm_root
from scripts.measure_kraken_okx_listing import syms
from scripts.measure_unlock_short import Market

INDEX = {"DEFIUSDT", "BLUEBIRDUSDT", "FOOTBALLUSDT", "BTCDOMUSDT"}      # не монеты
FEED = "events_probe/probe_data/binance_cms.json"
DAY = pd.Timedelta(days=1)
spot_events = d.events                                       # события №28, до подмены


def stops() -> dict[str, list[pd.Timestamp]]:
    """Перп → дни, после которых торгов нет хотя бы двое суток (перп могли потом вернуть)."""
    out = {}
    for p in sorted((bm_root() / "klines_1d").iterdir()):
        rows = (x.split(",") for f in p.glob("*.csv") for x in f.read_text().splitlines())
        v = sorted({int(r[0]) // 86_400_000 for r in rows if r[0].isdigit() and float(r[5]) > 0})
        out[p.name] = [pd.Timestamp(a, unit="D", tz="UTC")
                       for a, b in zip(v, [*v[1:], 10**6], strict=True) if b - a > 2]
    return out


def named(title: str) -> set[str]:
    """Монеты, названные в заголовке прямо. Контракты с залогом в монете (COIN-M) не берём."""
    if "USDⓈ-M" not in title and re.search(r"coin-m", title, re.I):
        return set()
    t = re.sub(r"COIN-M .*|USDⓈ-M(argined)?|USDT-Margined", " ", title)
    return {x.removesuffix("USDT") for x in re.findall(r"\b[A-Z0-9]{2,}\b", t)}


def events() -> list[dict]:
    """Объявление о снятии перпов USDT → монеты. Названы прямо — берём их; «Multiple» — перпы, что
    остановились в даты из заголовка. Одну дату называют два объявления — считаем от позднего."""
    if hasattr(events, "got"):
        return events.got
    arts = json.loads((bm_root().parent / FEED).read_text())["161"]
    stop, out = stops(), {}
    spot = [(e["sym"], e["t0"]) for e in spot_events()]
    for a in sorted(arts, key=lambda a: int(a["releaseDate"])):
        t = a["title"]
        if not t.startswith("Binance Futures Will Delist"):
            continue
        t0 = pd.Timestamp(int(a["releaseDate"]), unit="ms", tz="UTC")
        dates = [pd.Timestamp(x, tz="UTC") for x in re.findall(r"\d{4}-\d{2}-\d{2}", t)]
        names = named(t)
        for s in sorted(syms() - INDEX):
            tk = s.removesuffix("USDT")
            if "Multiple" not in t and tk not in names:
                continue
            ends = [x for x in stop.get(s, []) if t0.floor("D") <= x <= t0 + 10 * DAY]
            if "Multiple" in t and dates:
                ends = [x for x in ends if x in dates]
            elif len(dates) == 1:
                ends = dates
            if not ends or (t0 + d.DELAY).ceil("h") >= ends[0]:
                continue                                     # снимают в тот же день — не успеть
            if any(x == s and -5 * DAY <= t0 - b <= 30 * DAY for x, b in spot):
                continue                                     # монету снимают и со спота: это №28
            out[(s, ends[0])] = dict(ann=a["code"], t0=t0, token=tk, sym=s, t_delist=ends[0],
                                     title=t)
    events.got = list(out.values())
    return events.got


d.events = events


def cmd_events(_a) -> None:
    e = pd.DataFrame(events())
    print(f"событий {len(e)}, объявлений {e['ann'].nunique()}; по годам",
          e.groupby(e["t0"].dt.year).size().to_dict())
    hold = (e["t_delist"] - (e["t0"] + d.DELAY).dt.ceil("h")).dt.total_seconds() / 86400
    print("срок сделки, дней:", hold.describe().round(1).to_dict())
    for _, g in e.groupby("ann", sort=False):
        print(f"  {g['t0'].iloc[0]:%Y-%m-%d %H:%M} → {g['t_delist'].iloc[0]:%m-%d} "
              f"{', '.join(g['token'])}")


def cmd_fetch(_a) -> None:
    d.cmd_fetch(None)
    m.cmd_fetch(None)


def cmd_run(_a) -> None:
    t = m.build()
    t.to_pickle(d.droot() / "trades_futures_delist.pkl")
    st, y = t["how"] == "стоп", t["t0"].dt.year
    lo, hi = u.ci95(t, "net")
    print(f"сделок {len(t)} из {len(events())}, объявлений {t['ann'].nunique()}; перп уже стоял: "
          f"{', '.join(t.attrs['dead']) or 'нет'}")
    print(f"  net {t['net'].mean():+.2%} на сделку ({t['net'].mean() / m.STOP:+.2f}R) [95% ДИ "
          f"{lo:+.2%}; {hi:+.2%}], медиана {t['net'].median():+.2%}, в плюсе "
          f"{(t['net'] > 0).mean():.0%}")
    print(f"  цена {t['gross'].mean():+.2%}, фандинг {t['fund'].mean():+.2%}; стоп в "
          f"{int(st.sum())}, средний {t.loc[st, 'net'].mean():+.1%}, худшая {t['net'].min():+.1%}")
    ok_p, ok_m = t["plac"].notna(), t["mkt"].notna()
    ex_p = (t.loc[ok_p, "net"] - t.loc[ok_p, "plac"]).mean()
    ex_m = (t.loc[ok_m, "net"] - t.loc[ok_m, "mkt"]).mean()
    wo5 = t.drop(t["net"].nlargest(5).index)["net"].mean()
    by = t.groupby("ann")["net"].sum()
    share = by.max() / by.sum() if by.sum() > 0 else math.nan
    order = t.groupby("ann")["t0"].first().sort_values().index
    half = [t[t["ann"].isin(x)]["net"].mean() for x in np.array_split(order, 2)]
    print(f"  плацебо {t['plac'].mean():+.2%} (есть у {int(ok_p.sum())}), сверх {ex_p:+.2%}; рынок "
          f"{t['mkt'].mean():+.2%}, сверх {ex_m:+.2%}; без 5 лучших {wo5:+.2%}; лучшее объявление "
          f"{share:.0%}; половины {half[0]:+.2%} и {half[1]:+.2%}")
    print("  по годам:", ", ".join(f"{k} {g.mean():+.1%} ({len(g)})"
                                   for k, g in t["net"].groupby(y)))
    crit = {
        "1 net > 0 и нижняя граница 95% ДИ > 0": t["net"].mean() > 0 and lo > 0,
        "2 сверх плацебо «та же монета» > 0": ex_p > 0,
        "3 сверх рынка > 0": ex_m > 0,
        "4 без 5 лучших > 0": wo5 > 0,
        "5 лучшее объявление < 30% суммы": share < 0.30,
        "6 net > 0 в обеих половинах": min(half) > 0,
        "7 худшая сделка не хуже −60%": t["net"].min() >= -0.60,
    }
    for k, ok in crit.items():
        print(f"  {'✓' if ok else '✗'} {k}")
    print("ИТОГ:", "мало сделок, вывода нет" if len(t) < 30
          else "КАНДИДАТ" if all(crit.values()) else "не кандидат")
    print("\n== Описательно, не критерий")
    print(f"  обычное исполнение стопа: net {t['net_soft'].mean():+.2%}")
    print(f"  издержки вдвое выше: net {(t['net'] - 2 * (m.TAKER + m.SLIP)).mean():+.2%}")
    mk = Market()
    x = pd.DataFrame([sp.excess(mk, r._asdict(), set(t["sym"])) for r in t.itertuples()],
                     columns=["own", "peers"], index=t.index)
    print(f"  дни 2–9 без стопа, где перп ещё жив: монета {x['own'].mean():+.2%}, похожие "
          f"{x['peers'].mean():+.2%} (n {int(x.notna().all(axis=1).sum())})")
    for r in t.nsmallest(5, "net").itertuples():
        print(f"  худшие: {r.token} {r.t_in:%Y-%m-%d} {r.net:+.1%} {r.how}")


def main() -> None:
    cmds = {"events": cmd_events, "fetch": cmd_fetch, "run": cmd_run}
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("cmd", choices=cmds)
    a = ap.parse_args()
    cmds[a.cmd](a)


if __name__ == "__main__":
    main()
