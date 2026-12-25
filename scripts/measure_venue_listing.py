"""Замер №39: повторяется ли №36-Б (шорт через сутки после листинга) на Coinbase и Bithumb
(docs/measurements/2026-12-25-venue-listing.md).

  export DATA_ROOT="/Users/mac/bot ctypto/data"
  .venv/bin/python -m scripts.measure_venue_listing moments
  .venv/bin/python -m scripts.measure_venue_listing selftest
  .venv/bin/python -m scripts.measure_venue_listing fetch
  .venv/bin/python -m scripts.measure_venue_listing run

Ленты объявлений у этих бирж нет, поэтому событие — первая сделка монеты на бирже: у Coinbase сделка
с номером 1 пары к доллару (снятые с торгов пары биржа тоже отдаёт), у Bithumb первая минутная свеча
пары к воне (только нынешние пары). Правило сделки — B из measure_upbit_listing без правок.
"""
from __future__ import annotations

import argparse
import json
import os
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd

from scripts.binance_metrics_fetch import root as bm_root

CB = "https://api.exchange.coinbase.com"
BT = "https://api.bithumb.com/v1"
UA = {"User-Agent": "research-fetch/1.0", "Accept": "application/json"}


def vroot() -> Path:
    p = Path(os.environ.get("DATA_ROOT", "data")) / "cache_research" / "venues"
    p.mkdir(parents=True, exist_ok=True)
    return p


def get(url: str, tries: int = 6):
    for k in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (400, 404):
                return None
            time.sleep(2 + 3 * k)
        except (urllib.error.URLError, TimeoutError, OSError):
            time.sleep(2 + 3 * k)
    raise RuntimeError(f"не скачалось: {url}")


def perp_of(tk: str, syms: set[str]) -> str | None:
    return next((x for x in (f"{tk}USDT", f"1000{tk}USDT", f"1000000{tk}USDT", f"1M{tk}USDT")
                 if x in syms), None)


def coinbase_first(pid: str) -> str | None:
    """Время сделки №1; если нумерация пары начинается позже — самая ранняя из найденных."""
    time.sleep(0.5)
    for after in (2, 1000, 100_000):
        x = get(f"{CB}/products/{pid}/trades?limit=1000&after={after}")
        if x:
            return min(x, key=lambda t: t["trade_id"])["time"]
    return None


def bithumb_first(m: str) -> str | None:
    """Начало первой минутной свечи: сначала первый день, потом час, потом минута. Раньше 2021 года
    точность не нужна. Параметр to у биржи — в корейском времени."""
    to, first = "", None
    while True:
        time.sleep(0.35)
        x = get(f"{BT}/candles/days?market={m}&count=200{to}")
        if not isinstance(x, list) or not x:
            break
        first = min(c["candle_date_time_utc"] for c in x)
        if len(x) < 200 or first < "2020-12":
            break
        to = f"&to={min(c['candle_date_time_kst'] for c in x)}"
    if first is None or first < "2020-12":
        return first
    end = pd.Timestamp(first) + pd.Timedelta(days=1)
    for unit, n in ((60, 24), (1, 60)):
        time.sleep(0.35)
        kst = end + pd.Timedelta(hours=9)
        x = get(f"{BT}/candles/minutes/{unit}?market={m}&count={n}&to={kst:%Y-%m-%dT%H:%M:%S}")
        x = [c["candle_date_time_utc"] for c in x or [] if c["candle_date_time_utc"] >= first]
        if not x:
            raise RuntimeError(f"{m}: нет свечей {unit} мин до {end}")
        end = pd.Timestamp(min(x)) + pd.Timedelta(minutes=unit)
    return min(x)


def cmd_moments(_a) -> None:
    prod = [p["id"] for p in get(f"{CB}/products") if p["quote_currency"] in ("USD", "USDC")]
    syms = {q.stem for q in (bm_root() / "index").glob("*.txt")}
    mk = [m["market"] for m in get(f"{BT}/market/all") if m["market"].startswith("KRW-")]
    mk = [m for m in mk if perp_of(m[4:], syms)]
    for name, ids, f in (("coinbase", prod, coinbase_first), ("bithumb", mk, bithumb_first)):
        p = vroot() / f"{name}_first.json"
        have = json.loads(p.read_text()) if p.exists() else {}
        todo = [i for i in ids if i not in have]
        with ThreadPoolExecutor(8) as ex:
            for k, (i, t) in enumerate(zip(todo, ex.map(f, todo), strict=True), 1):
                have[i] = t
                if k % 50 == 0 or k == len(todo):
                    p.write_text(json.dumps(have, indent=0))
                    print(f"{name}: {k}/{len(todo)} {time.strftime('%H:%M:%S')}", flush=True)
        print(name, "пар", len(have), "без первой сделки", sum(v is None for v in have.values()))


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    cmds = {"moments": cmd_moments}
    for c in cmds:
        sub.add_parser(c)
    a = ap.parse_args()
    cmds[a.cmd](a)


if __name__ == "__main__":
    main()
