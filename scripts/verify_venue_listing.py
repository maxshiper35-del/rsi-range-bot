"""Независимая сверка №39 и №42 (шорт через сутки после листинга на Coinbase, Bithumb, Kraken, OKX):
свой отбор событий, часовые свечи, расчёт сделки из verify_upbit_listing. Потом все шесть бирж.

  export DATA_ROOT="/Users/mac/bot ctypto/data"
  .venv/bin/python -m scripts.verify_venue_listing

Из основного расчёта берутся только готовые сделки — для сравнения одна к одной.
"""
from __future__ import annotations

import json
import re

import numpy as np
import pandas as pd

from scripts import verify_upbit_listing as v
from scripts.measure_trend_basket import symbols
from scripts.verify_funding_basket import read_daily, read_events

DAY, RES = v.DAY, v.RES
OLD_NAME = {"RENDER": "RNDR", "POL": "MATIC", "S": "FTM", "SKY": "MKR", "A": "EOS", "G": "GAL",
            "KAIA": "KLAY", "SYRUP": "MPL", "AWE": "STPT", "MNT": "BIT"}
SKIP = {"USDC", "USDT", "DAI", "PAXG", "XAUT", "USDE", "USD1", "RLUSD", "PYUSD", "USDS", "EURC"}
FROM, TO = pd.Timestamp("2021-01-01"), pd.Timestamp("2026-11-13")
OLD = ("upbit", "binance", "coinbase", "bithumb")


def binance_spot() -> list[tuple[pd.Timestamp, str]]:
    x = json.loads((RES / "events_probe" / "probe_data" / "binance_cms.json").read_text())["48"]
    out, seen = [], set()
    for a in sorted(x, key=lambda a: int(a["releaseDate"])):
        t = a["title"]
        hit = t.startswith("Binance Will List ") or (t.startswith("Introducing ") and any(
            w in t for w in ("HODLer Airdrops", "Launchpool", "Megadrop")))
        for w in re.findall(r"\(([A-Z0-9]{1,12})\)", t) if hit else []:
            if w not in seen:
                seen.add(w)
                out.append((pd.Timestamp(int(a["releaseDate"]), unit="ms"), w))
    return out


def first(venue: str) -> list[tuple[pd.Timestamp, str]]:
    got: dict[str, pd.Timestamp] = {}
    for pair, t in json.loads((RES / "venues" / f"{venue}_first.json").read_text()).items():
        w = pair.replace("KRW-", "").split("-")[0]
        ts = pd.Timestamp(t[:19])
        got[w] = ts if w not in got else min(got[w], ts)
    return sorted((ts, w) for w, ts in got.items() if OLD_NAME.get(w) not in got)


def first42(venue: str) -> list[tuple[pd.Timestamp, str]]:
    """Kraken и OKX: тикер → [пара, время, цена биржи к цене перпа]; чужие монеты — вон."""
    x = json.loads((RES / "venues" / f"{venue}_first.json").read_text())
    return sorted((pd.Timestamp(t[:19]), w) for w, (_, t, r) in x.items()
                  if t and r and abs(np.log(r)) <= 0.29)


def main() -> None:
    have = {s: d for s in symbols() if (d := read_daily(s)) is not None}
    bad = {k for k, r in json.loads((RES / "venues" / "price_check.json").read_text()).items()
           if not r or abs(np.log(r)) > 0.29}
    rows = []
    for venue, lst in (("upbit", v.notices()), ("binance", binance_spot()),
                       ("coinbase", first("coinbase")), ("bithumb", first("bithumb")),
                       ("kraken", first42("kraken")), ("okx", first42("okx"))):
        for ts, w in lst:
            s = next((x for x in (f"{w}USDT", f"1000{w}USDT", f"1000000{w}USDT", f"1M{w}USDT")
                      if x in have), None)
            lo = pd.Timestamp("2022-01-01") if venue == "binance" else FROM
            if s is None or w in SKIP or f"{venue}:{w}" in bad or not lo <= ts <= TO + DAY:
                continue
            d, day = have[s], ts.normalize()
            if day in d.index and day - DAY in d.index and (d.index < day).sum() >= 7:
                rows.append(dict(ts=ts, day=day, token=w, sym=s, venue=venue,
                                 qv=d["qv"][day - DAY]))
    e = pd.DataFrame(rows).sort_values("ts", ignore_index=True)

    def near(r, venues: tuple[str, ...], back: bool = False) -> bool:
        x = e[(e["sym"] == r.sym) & e["venue"].isin(venues) & (e["venue"] != r.venue)]
        gap = r.ts - x["ts"]
        return bool(((gap >= pd.Timedelta(0) if back else True) & (gap.abs() <= 8 * DAY)).any())

    rule = {"upbit": lambda r: False, "binance": lambda r: near(r, ("upbit",)),
            "coinbase": lambda r: near(r, ("upbit", "binance")) or near(r, ("bithumb",), True),
            "bithumb": lambda r: near(r, ("upbit", "binance")) or near(r, ("coinbase",), True),
            "kraken": lambda r: near(r, OLD) or near(r, ("okx",), True),
            "okx": lambda r: near(r, OLD) or near(r, ("kraken",), True)}
    e = e[[not rule[r.venue](r) for r in e.itertuples()]].reset_index(drop=True)
    fund = {s: read_events(s) for s in e["sym"].unique()}
    px = {k: v.candles(r.sym, r.ts, r.ts + 17 * DAY) for k, r in e.iterrows()}
    e["net"] = [v.short(px[k], fund[r.sym], r.ts + DAY, 7, 0.30) for k, r in e.iterrows()]
    print("== Сверка с основным расчётом")
    for venue in ("coinbase", "bithumb", "kraken", "okx"):
        t = pd.read_pickle(RES / "venues" / f"trades_{venue}.pkl")
        m = e[e["venue"] == venue].merge(t[["token", "net"]], on="token", how="outer",
                                         suffixes=("", "_main"), indicator=True)
        b = m.dropna(subset=["net", "net_main"])
        print(f"  {venue}: совпало {len(b)}, корреляция {b['net'].corr(b['net_main']):.3f}, "
              f"среднее {b['net'].mean():+.2%} против {b['net_main'].mean():+.2%}; без пары "
              f"{m.loc[m['_merge'] != 'both', ['token', '_merge']].values.tolist()}")

    days = pd.date_range(FROM, max(d.index[-1] for d in have.values()))
    names = list(have)
    o = pd.DataFrame({s: v.open_of(s) for s in names}).reindex(days)
    qv = pd.DataFrame({s: have[s]["qv"] for s in names}).reindex(days)
    cf = pd.DataFrame({s: v.day_funding(s) for s in names}).reindex(days).fillna(0.0).cumsum()
    dif = []
    for r in e.itertuples():
        a, b, q = r.day + 2 * DAY, r.day + 9 * DAY, qv.loc[r.day - DAY]
        if b > days[-1]:
            dif.append(np.nan)
            continue
        close = set(e.loc[(e["day"] - r.day).abs() <= 10 * DAY, "sym"])
        pool = [s for s in names if s not in close and r.qv / 2 <= q[s] <= r.qv * 2]
        g = 1 - o.loc[b] / o.loc[a] + cf.loc[b - DAY] - cf.loc[a - DAY]
        dif.append(g[r.sym] - g[pool].mean())
    e["dif"] = dif

    print("\n== По биржам: сделка по часовым свечам; против похожих монет, дни 2–9")
    for nm, g in [*e.groupby("venue", sort=False), ("Kraken и OKX", e[~e["venue"].isin(OLD)]),
                  ("все шесть", e)]:
        print(f"  {nm:12s} {v.ci(g['net'], g['day'])}\n  {'':12s} против похожих "
              f"{v.ci(g['dif'], g['day'])}")
    print("\n== По годам, все шесть")
    for y, g in e.groupby(e["ts"].dt.year):
        print(f"  {y}: n {len(g)}, net {g['net'].mean():+.2%}, медиана {g['net'].median():+.2%}, "
              f"против похожих {g['dif'].mean():+.2%}")
    print("\n== Чувствительность, все шесть (описательно)")
    for d_in, hold, st in ((1, 3, 0.3), (1, 14, 0.3), (1, 7, 0.2), (1, 7, 0.5), (1, 7, 9.0),
                           (3, 7, 0.3), (7, 7, 0.3)):
        z = pd.Series([v.short(px[k], fund[r.sym], r.ts + d_in * DAY, hold, st)
                       for k, r in e.iterrows()], index=e.index)
        print(f"  вход через {d_in} сут, {hold:2d} дн, стоп {st:4.0%}: {v.ci(z, e['day'])}")
    print("\n== Счёт: 10% капитала на сделку, все биржи подряд")
    for nm, g in (("все шесть", e), ("Upbit, Binance, Coinbase", e[e["venue"].isin(OLD[:3])])):
        g = g.dropna(subset=["net"]).assign(end=lambda x: x["ts"] + 8 * DAY).sort_values("end")
        for y0 in (2021, 2023, 2025):
            z = g[g["ts"].dt.year >= y0]
            eq = (1 + 0.10 * z["net"]).cumprod()
            yrs = (TO - pd.Timestamp(f"{y0}-01-01")).days / 365
            over = max(int(((z["ts"] <= t) & (z["end"] > t)).sum()) for t in z["ts"])
            print(f"  {nm:25s} с {y0}: {eq.iloc[-1] ** (1 / yrs) - 1:+.1%} в год, просадка "
                  f"{(1 - eq / eq.cummax().clip(lower=1)).max():.1%}, сделок в год "
                  f"{len(z) / yrs:.0f}, одновременно до {over}")
    e.to_pickle(RES / "venues" / "verify_listing.pkl")


if __name__ == "__main__":
    main()
