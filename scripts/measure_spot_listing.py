"""Замер №38: повторяется ли №36-Б (шорт через сутки после листинга на Upbit) на листингах других
бирж — Binance (главное) и Bybit (docs/measurements/2026-12-25-spot-listing.md).

  export DATA_ROOT="/Users/mac/bot ctypto/data"
  .venv/bin/python -m scripts.measure_spot_listing selftest
  .venv/bin/python -m scripts.measure_spot_listing fetch
  .venv/bin/python -m scripts.measure_spot_listing run
  .venv/bin/python -m scripts.measure_spot_listing forward

Правило сделки — B из measure_upbit_listing без правок. События рядом с листингом на Upbit
(±8 дней) не берутся: проверка должна быть на других монетах и датах.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time
from pathlib import Path

import numpy as np
import pandas as pd

from scripts import delist_forward as df
from scripts import measure_delist_short as d
from scripts import measure_upbit_listing as u
from scripts.binance_metrics_fetch import HOST, fetch, run_calls
from scripts.binance_metrics_fetch import root as bm_root
from scripts.measure_listing_short import jobs_for, load_funding
from scripts.measure_monitoring_tag import load_live
from scripts.measure_unlock_short import Market, ci

DAY = u.DAY
BN_LIST = re.compile(r"^Binance Will List |^Introducing .*(HODLer Airdrops|Launchpool|Megadrop)")
BY_LIST = re.compile(r"^Bybit to List .* on Spot|^New Listing: [A-Z0-9]+/USDT —")


def tickers(title: str, venue: str) -> list[str]:
    if venue == "binance":
        out = re.findall(r"\(([A-Z0-9]{1,12})\)", title) if BN_LIST.search(title) else []
    else:
        out = []
        if BY_LIST.search(title):
            out = re.findall(r"\(([A-Z0-9]{1,12})\)", title) or \
                re.findall(r"^New Listing: ([A-Z0-9]+)/USDT|^Bybit to List ([A-Z0-9]+) on", title)
            out = [x if isinstance(x, str) else x[0] or x[1] for x in out]
    return [x for x in out if x not in u.STABLE]


def events(venue: str) -> list[dict]:
    """Первое объявление о споте монеты на бирже; перп Binance живой и старше 7 дней."""
    res = d.droot().parent
    if venue == "binance":
        raw = json.loads((res / "events_probe" / "probe_data" / "binance_cms.json").read_text())
        rows = [(a["releaseDate"], a["title"]) for a in raw["48"]]
    else:
        raw = json.loads((res / "upbit" / "bybit_new_crypto.json").read_text())
        rows = [(a["dateTimestamp"], a["title"]) for a in raw]
    syms = {q.stem for q in (bm_root() / "index").glob("*.txt")}
    upbit = [(e["sym"], e["t0"]) for e in u.events()]
    out, seen = [], set()
    for ms, title in sorted((int(a), b) for a, b in rows):
        t0 = pd.Timestamp(ms, unit="ms", tz="UTC")
        for tk in tickers(title, venue):
            if tk in seen:
                continue
            seen.add(tk)
            s = next((x for x in (f"{tk}USDT", f"1000{tk}USDT", f"1000000{tk}USDT", f"1M{tk}USDT")
                      if x in syms), None)
            if not s or t0 < pd.Timestamp("2022-01-01", tz="UTC"):
                continue
            q, day = u.daily_volume(s, t0), t0.floor("D")
            if min(q.get(day, 0), q.get(day - DAY, 0)) <= 0 or \
                    sum(1 for k, v in q.items() if k < day and v > 0) < 7:
                continue
            if any(x == s and abs(y - t0) <= 8 * DAY for x, y in upbit):
                continue
            out.append(dict(ann=day, t0=t0, token=tk, sym=s))
    return out


def cmd_fetch(_a) -> None:
    calls, need = [], {}
    for e in events("binance") + events("bybit"):
        calls += [lambda s=e["sym"], day=day: fetch(
            f"{HOST}/daily/klines/{s}/1m/{s}-1m-{day}.zip", u.minute_file(s, day))
            for day in u.days_of(e)]
        need.setdefault(e["sym"], set()).update(u.months_of(e))
        for s in d.BASKET:
            need.setdefault(s, set()).update(d.months(e["t0"], e["t0"] + 10 * DAY))
    for s, ms in need.items():
        calls += jobs_for(s, sorted(ms))
    run_calls(calls)


def excess(mk: Market, e: dict, near: set[str]) -> tuple[float, float]:
    """(шорт монеты, шорт похожих) с полуночи через 19–43 часа на 7 дней, без стопа и издержек."""
    day = e["t0"].tz_localize(None).normalize()
    a, b, q = day + 2 * DAY, day + 9 * DAY, mk.qv.loc[day - DAY]
    if b > mk.o.index[-1] or e["sym"] not in q.index:
        return np.nan, np.nan
    v = q[e["sym"]]
    pool = [s for s in q.index[(q >= v / 2) & (q <= v * 2)] if s not in near]
    own = mk.raw(a, b, [e["sym"]])[e["sym"]]
    return float(own), float(mk.raw(a, b, pool).mean()) if pool else np.nan


def report(mk: Market, ev: list[dict], name: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Сделки правила Б по событиям и дни 2–9 против похожих монет (dif)."""
    allm = sorted({m for e in ev for m in d.months(e["t0"], e["t0"] + 10 * DAY)})
    bk = {s: (px, load_funding(s, allm)) for s in d.BASKET
          if (px := load_live(s, allm)) is not None}
    data = []
    for e in ev:
        m1, h1 = u.load_minutes(e), load_live(e["sym"], u.months_of(e))
        if m1 is not None and h1 is not None:
            data.append((e, m1, h1, load_funding(e["sym"], u.months_of(e))))
    t = u.build(u.B, data, bk)
    x = []
    for e in ev:
        near = {y["sym"] for y in ev if abs((y["t0"] - e["t0"]).days) <= 10}
        x.append(excess(mk, e, near))
    ex = pd.DataFrame(x, columns=["own", "peers"])
    ex["ann"], ex["t0"] = [e["ann"] for e in ev], [e["t0"] for e in ev]
    ex["dif"] = dif = ex["own"] - ex["peers"]
    lo, hi = u.ci95(t, "net")
    l2, h2 = ci(dif, ex["ann"])
    print(f"\n== {name}: событий {len(ev)}, сделок {len(t)}")
    print("  по годам:", ", ".join(f"{k} {g['net'].mean():+.1%} ({len(g)})"
                                   for k, g in t.groupby(t["t0"].dt.year)))
    print(f"  net {t['net'].mean():+.2%} [95% ДИ {lo:+.2%}; {hi:+.2%}], медиана "
          f"{t['net'].median():+.2%}, в плюсе {(t['net'] > 0).mean():.0%}, стоп в "
          f"{int((t['how'] == 'стоп').sum())}, худшая {t['net'].min():+.1%}; фандинг "
          f"{t['fund'].mean():+.2%}")
    print(f"  дни 2–9: монета {ex['own'].mean():+.2%}, похожие {ex['peers'].mean():+.2%}, "
          f"разница {dif.mean():+.2%} [90% ДИ {l2:+.2%}; {h2:+.2%}], медиана "
          f"{dif.median():+.2%}")
    return t, ex


def cmd_run(_a) -> None:
    mk = Market()
    for venue, name in (("binance", "Binance — главное"), ("bybit", "Bybit — описательно")):
        t, ex = report(mk, events(venue), name)
        dif = ex["dif"]
        if venue == "binance":
            ok = t["net"].mean() > 0 and dif.mean() >= 0.025
            print("  ВЫВОД: " + ("подтверждает №36-Б" if ok else "опровергает №36-Б"
                                 if dif.mean() <= 0 else "неясно"))


def forward_articles() -> list[dict]:
    """Статьи раздела новых листингов после слепка 14.11.2026."""
    p = Path(os.environ.get("DATA_ROOT", "data")) / "forward" / "upbit" / "binance_listings.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    kept = {x["code"]: x for x in json.loads(p.read_text())} if p.exists() else {}
    start = int(pd.Timestamp("2026-11-14 08:50", tz="UTC").timestamp() * 1000)
    for page in range(1, 40):
        cat = (df.get(d.CMS.replace("catalogId=161", "catalogId=48").format(page=page)).get("data")
               or {}).get("catalogs") or []
        new = [a for a in (cat[0]["articles"] if cat else [])
               if a["releaseDate"] > start and a["code"] not in kept]
        for a in new:
            kept[a["code"]] = {k: a[k] for k in ("code", "title", "releaseDate")}
        if not new:
            break
        time.sleep(2)
    p.write_text(json.dumps(list(kept.values()), ensure_ascii=False, indent=0))
    return sorted(kept.values(), key=lambda a: a["releaseDate"])


def forward_events(perps: set[str], upbit: list[dict]) -> list[dict]:
    ev, seen = [], {e["token"] for e in events("binance")}
    for a in forward_articles():
        t0 = pd.Timestamp(a["releaseDate"], unit="ms", tz="UTC")
        for tk in tickers(a["title"], "binance"):
            if tk in seen:
                continue
            seen.add(tk)
            s, why = u.check_perp(tk, t0, perps)
            if not why and any(e["sym"] == s and abs(e["t0"] - t0) <= 8 * DAY for e in upbit):
                why = "рядом листинг на Upbit, сделка идёт в №36-В"
            ev.append(dict(t0=t0, token=tk, sym=s, why=why))
    return ev


def cmd_forward(_a) -> None:
    now, perps = pd.Timestamp.now("UTC"), df.live_perps()
    ev = forward_events(perps, u.forward_events(perps))
    u.forward_table("№38 вперёд: листингов спота Binance после 14.11.2026", ev, now)


def selftest() -> None:
    f = tickers
    assert f("Binance Will List Hyperliquid (HYPE) with Seed Tag Applied", "binance") == ["HYPE"]
    assert f("Binance Will List Bluefin (BLUE) and Sui (SUI)", "binance") == ["BLUE", "SUI"]
    assert f("Introducing Genius Terminal (GENIUS) on Binance HODLer Airdrops! Earn", "binance") == ["GENIUS"]  # noqa: E501
    assert f("Binance Will Delist Foo (FOO)", "binance") == []
    assert f("Bybit to List KOR Protocol (KOR) on Spot", "bybit") == ["KOR"]
    assert f("Bybit to List RLTM on Spot", "bybit") == ["RLTM"]
    assert f("New Listing: ABC/USDT — Grab a Share of the 100,000 USDT Prize Pool", "bybit") == ["ABC"]  # noqa: E501
    assert f("New listing: SPOTUSDT Perpetual Contract, with up to 25x leverage", "bybit") == []
    print("самопроверка — OK")
    for v in ("binance", "bybit"):
        e = pd.DataFrame(events(v))
        print(v, "событий", len(e), e.groupby(e["t0"].dt.year).size().to_dict())


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    cmds = {"selftest": lambda _a: selftest(), "fetch": cmd_fetch, "run": cmd_run,
            "forward": cmd_forward}
    for c in cmds:
        sub.add_parser(c)
    a = ap.parse_args()
    cmds[a.cmd](a)


if __name__ == "__main__":
    main()
