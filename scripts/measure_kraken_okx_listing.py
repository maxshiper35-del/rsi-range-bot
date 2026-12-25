"""Замер №42: повторяется ли №36-Б (шорт через сутки после листинга) на Kraken и OKX
(docs/measurements/2026-12-26-kraken-okx-listing.md).

  export DATA_ROOT="/Users/mac/bot ctypto/data"
  .venv/bin/python -m scripts.measure_kraken_okx_listing moments
  .venv/bin/python -m scripts.measure_kraken_okx_listing selftest
  .venv/bin/python -m scripts.measure_kraken_okx_listing fetch
  .venv/bin/python -m scripts.measure_kraken_okx_listing run

Событие: у Kraken первая сделка пары монеты к доллару, у OKX время листинга самой ранней пары
(listTime), если до него нет свечей. Биржи отдают только живые пары. Правило, отбор и чтение — те
же, что в №39 (scripts/measure_venue_listing.py).
"""
from __future__ import annotations

import argparse
import json
import time

import pandas as pd

from scripts import delist_forward as df
from scripts import measure_spot_listing as sp
from scripts import measure_upbit_listing as u
from scripts import measure_venue_listing as vl
from scripts.binance_metrics_fetch import root as bm_root
from scripts.measure_unlock_short import daily

KR, OK = "https://api.kraken.com/0/public", "https://www.okx.com/api/v5"
VENUES = {"kraken": "Kraken", "okx": "OKX"}
KNOWN = {"XBT": "BTC", "XDG": "DOGE"}                    # имена Kraken
REUSED = {"ANTUSDT", "MDTUSDT", "NUUSDT"}                # были монетами, в 2026 тикер отдали акции
DAY = u.DAY


def syms() -> set[str]:
    """Перпы Binance на монеты: акции, металлы и индексы не берём."""
    p = vl.vroot() / "not_coins.json"
    if not p.exists():
        x = df.get(f"{df.BN}/fapi/v1/exchangeInfo")["symbols"]
        p.write_text(json.dumps(sorted(s["symbol"] for s in x
                                       if s.get("underlyingType") not in ("COIN", None))))
    not_coins = set(json.loads(p.read_text())) - REUSED
    return {q.stem for q in (bm_root() / "index").glob("*.txt")} - not_coins


def kraken_trade(pair: str, since: int) -> tuple[float, pd.Timestamp] | None:
    """Первая сделка пары не раньше since (наносекунды)."""
    for k in range(8):
        time.sleep(1.1 + 3 * k)
        x = vl.get(f"{KR}/Trades?pair={pair}&since={since}&count=1")
        if x and not x["error"]:
            t = next(v for k, v in x["result"].items() if k != "last")
            return (float(t[0][0]), pd.Timestamp(t[0][2], unit="s", tz="UTC")) if t else None
    raise RuntimeError(f"Kraken {pair}: {x}")


def okx_candle(inst: str, before: pd.Timestamp) -> tuple[pd.Timestamp, float] | None:
    """Последняя дневная свеча UTC, что началась раньше before: (начало, закрытие)."""
    time.sleep(0.2)
    x = vl.get(f"{OK}/market/history-candles?instId={inst}&bar=1Dutc&limit=1"
               f"&after={int(before.timestamp() * 1000)}")
    if x is None or x["code"] != "0":
        raise RuntimeError(f"OKX {inst}: {x}")
    return (pd.Timestamp(int(x["data"][0][0]), unit="ms", tz="UTC"), float(x["data"][0][4])) \
        if x["data"] else None


def cmd_moments(_a) -> None:
    """Монета → [пара, первая сделка, цена биржи к цене перпа на закрытии следующих суток]."""
    s = syms()
    for venue, rows in (("kraken", kraken_rows(s)), ("okx", okx_rows(s))):
        p = vl.vroot() / f"{venue}_first.json"
        have = json.loads(p.read_text()) if p.exists() else {}
        for k, (tk, pair, t0) in enumerate(rows, 1):
            if tk not in have:
                have[tk] = [pair, *moment(venue, tk, pair, t0, s)]
            if k % 25 == 0 or k == len(rows):
                p.write_text(json.dumps(have, indent=0))
                print(f"{venue}: {k}/{len(rows)} {time.strftime('%H:%M:%S')}", flush=True)


def kraken_rows(s: set[str]) -> list[tuple]:
    x = vl.get(f"{KR}/AssetPairs")["result"].values()
    base = ((p["wsname"].split("/")[0], p["altname"]) for p in x
            if p["quote"] == "ZUSD" and p.get("wsname"))
    return [(tk, pair, None) for b, pair in sorted(base) if vl.perp_of(tk := KNOWN.get(b, b), s)]


def okx_rows(s: set[str]) -> list[tuple]:
    best: dict[str, tuple] = {}
    for p in vl.get(f"{OK}/public/instruments?instType=SPOT")["data"]:
        if p["listTime"] and vl.perp_of(p["baseCcy"], s):
            row = (pd.Timestamp(int(p["listTime"]), unit="ms", tz="UTC"), p["instId"])
            best[p["baseCcy"]] = min(best.get(p["baseCcy"], row), row)
    return [(tk, pair, t0) for tk, (t0, pair) in sorted(best.items())]


def moment(venue: str, tk: str, pair: str, t0: pd.Timestamp | None, s: set[str]) -> list:
    if venue == "kraken":
        x = kraken_trade(pair, 0)
        t0 = x[1] if x else None
    if t0 is None or not vl.START <= t0 <= vl.END:
        return [t0 and t0.isoformat(), None]
    day = t0.floor("D")
    if venue == "okx" and okx_candle(pair, day - DAY):   # торговалась и раньше: пару пересоздали
        return [None, None]
    end = day + 2 * DAY
    x = kraken_trade(pair, int(end.timestamp()) * 10**9) if venue == "kraken" else \
        okx_candle(pair, end)
    px = x and (x[0] if venue == "kraken" else x[1])
    perp = vl.perp_of(tk, s)
    d = daily(perp)
    c = d["o"].get(end.tz_localize(None)) if d is not None else None
    return [t0.isoformat(), None if not px or not c else px * vl.per_coin(tk, perp) / float(c)]


def events() -> dict[str, list[dict]]:
    """Без событий ближе 8 дней к листингу той же монеты на уже проверенных биржах. Вышла на Kraken
    и OKX за 8 дней — событие остаётся у той, где раньше."""
    s = syms()
    known = [(e["sym"], e["t0"]) for e in
             [*u.events(), *sp.events("binance"), *vl.venue_events("coinbase", s),
              *vl.venue_events("bithumb", s)]]
    both = []
    for v in VENUES:
        x = json.loads((vl.vroot() / f"{v}_first.json").read_text())
        first = {tk: pd.Timestamp(t) for tk, (_, t, r) in x.items() if t and vl.same(r)}
        both += vl.venue_events(v, s, first)
    out: dict[str, list[dict]] = {v: [] for v in VENUES}
    for e in sorted(both, key=lambda e: e["t0"]):
        old = any(s == e["sym"] and abs(t - e["t0"]) <= 8 * DAY for s, t in known)
        twin = any(x["sym"] == e["sym"] and x["venue"] != e["venue"]
                   and e["t0"] - 8 * DAY <= x["t0"] <= e["t0"] for x in both)
        if not old and not twin:
            out[e["venue"]].append(e)
    return out


def cmd_fetch(_a) -> None:
    vl.fetch_minutes([e for v in events().values() for e in v])


def cmd_run(_a) -> None:
    vl.read_out(events(), VENUES)


def selftest() -> None:
    ev = events()
    for v, x in ev.items():
        assert len({e["token"] for e in x}) == len(x), v
        y = pd.Series([e["t0"].year for e in x]).value_counts().sort_index()
        print(f"{VENUES[v]}: событий {len(x)}, {y.to_dict()}")
    assert not {e["sym"] for x in ev.values() for e in x} & {"XAUUSDT", "TSLAUSDT"}
    print("самопроверка — OK")


def main() -> None:
    cmds = {"moments": cmd_moments, "selftest": lambda _a: selftest(), "fetch": cmd_fetch,
            "run": cmd_run}
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("cmd", choices=cmds)
    a = ap.parse_args()
    cmds[a.cmd](a)


if __name__ == "__main__":
    main()
