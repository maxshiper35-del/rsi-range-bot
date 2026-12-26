"""Замер №46: сильнее ли шорт после листинга, если монету перед входом разогнали
(docs/measurements/2026-12-26-listing-pump.md).

  export DATA_ROOT="/Users/mac/bot ctypto/data"
  .venv/bin/python -m scripts.verify_venue_listing            # готовит сделки шести бирж
  .venv/bin/python -m scripts.measure_listing_pump train
  .venv/bin/python -m scripts.measure_listing_pump run

train — Upbit, Binance, Coinbase: по ним выбран признак и порог.
run   — Bithumb, Kraken, OKX: проверка один раз.
Разгон — ход перпа за четыре дня: от трёх суток до листинга до входа через сутки после него.
"""
from __future__ import annotations

import argparse

import numpy as np
import pandas as pd

from scripts import verify_upbit_listing as v

TRAIN, TEST = ("upbit", "binance", "coinbase"), ("bithumb", "kraken", "okx")
HOT = 0.20                               # верхняя треть учебных сделок начинается с +19.1%
DAY, HOUR = v.DAY, pd.Timedelta(hours=1)


def price(px: pd.DataFrame, t: pd.Timestamp) -> float:
    i = px.index.searchsorted(t)
    return px["o"].iloc[i] if i < len(px) and px.index[i] - t <= 3 * HOUR else np.nan


def runup(s: str, ts: pd.Timestamp) -> float:
    px = v.candles(s, ts - 4 * DAY, ts + 2 * DAY)
    return price(px, (ts + DAY).ceil("h")) / price(px, ts.floor("h") - 3 * DAY) - 1


def trades(venues: tuple[str, ...]) -> pd.DataFrame:
    e = pd.read_pickle(v.RES / "venues" / "verify_listing.pkl")
    e = e[e["venue"].isin(venues)].dropna(subset=["net"]).reset_index(drop=True)
    e["up"] = [runup(r.sym, r.ts) for r in e.itertuples()]
    return e


def line(g: pd.DataFrame) -> str:
    return (f"net {v.ci(g['net'], g['day'])}\n    против похожих {v.ci(g['dif'], g['day'])}, хуже "
            f"−25% {(g['net'] < -0.25).mean():.0%}")


def show(e: pd.DataFrame) -> None:
    print(f"сделок {len(e)}, без цены за 3 дня до листинга {int(e['up'].isna().sum())}; связь "
          f"разгона с net {e['up'].corr(e['net']):+.2f}, с разницей {e['up'].corr(e['dif']):+.2f}")
    for nm, g in ((f"разгон ≥ {HOT:.0%}", e[e["up"] >= HOT]), ("остальные", e[e["up"] < HOT])):
        print(f"  {nm}: {line(g)}\n    по биржам: " + ", ".join(
            f"{k} {z['net'].mean():+.1%}/{z['dif'].mean():+.1%} ({len(z)})"
            for k, z in g.groupby("venue")) + "\n    по годам: " + ", ".join(
            f"{y} {z['net'].mean():+.1%}/{z['dif'].mean():+.1%} ({len(z)})"
            for y, z in g.groupby(g["ts"].dt.year)))


def cmd_run(_a) -> None:
    e = trades(TEST)
    show(e)
    hot, rest = e[e["up"] >= HOT], e[e["up"] < HOT]
    rng, days = np.random.default_rng(46), hot["day"].unique()
    by = [hot.loc[hot["day"] == d, "net"].to_numpy() for d in days]
    lo = np.percentile([np.concatenate([by[i] for i in rng.integers(0, len(by), len(by))]).mean()
                        for _ in range(4000)], 2.5)
    crit = {
        "1 разогнанные: net > 0, нижняя граница 95% ДИ > 0": hot["net"].mean() > 0 and lo > 0,
        "2 разогнанные: хуже похожих монет на 2.5% и больше": hot["dif"].mean() >= 0.025,
        "3 разница с похожими больше, чем у остальных": hot["dif"].mean() > rest["dif"].mean(),
    }
    for k, ok in crit.items():
        print(f"  {'✓' if ok else '✗'} {k}")
    print("ИТОГ:", "подтверждено" if all(crit.values()) else "не подтверждено")
    print("\n== Описательно: все шесть бирж")
    show(pd.concat([e, trades(TRAIN)], ignore_index=True))


def main() -> None:
    cmds = {"train": lambda _a: show(trades(TRAIN)), "run": cmd_run}
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("cmd", choices=cmds)
    a = ap.parse_args()
    cmds[a.cmd](a)


if __name__ == "__main__":
    main()
