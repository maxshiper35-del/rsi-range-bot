"""Замер №39: повторяется ли №36-Б (шорт через сутки после листинга) на Coinbase и Bithumb
(docs/measurements/2026-12-25-venue-listing.md).

  export DATA_ROOT="/Users/mac/bot ctypto/data"
  .venv/bin/python -m scripts.measure_venue_listing moments
  .venv/bin/python -m scripts.measure_venue_listing selftest
  .venv/bin/python -m scripts.measure_venue_listing fetch
  .venv/bin/python -m scripts.measure_venue_listing run
  .venv/bin/python -m scripts.measure_venue_listing forward

forward — проверка вперёд №39-В: Coinbase после 13.11.2026 и общий счёт трёх бирж с 25.12.2026.

moments сначала требует дневных свечей Upbit (measure_korea_pump fetch): из них курс воны.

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

from scripts import delist_forward as df
from scripts import measure_delist_short as d
from scripts import measure_spot_listing as sp
from scripts import measure_upbit_listing as u
from scripts.binance_metrics_fetch import HOST, fetch, run_calls
from scripts.binance_metrics_fetch import root as bm_root
from scripts.measure_listing_short import jobs_for
from scripts.measure_unlock_short import Market, daily

CB = "https://api.exchange.coinbase.com"
BT = "https://api.bithumb.com/v1"
UA = {"User-Agent": "research-fetch/1.0", "Accept": "application/json"}
START, END = pd.Timestamp("2021-01-01", tz="UTC"), pd.Timestamp("2026-11-13", tz="UTC")
DAY = u.DAY
BACKED = u.STABLE | {"PAXG", "XAUT"}                     # привязаны к доллару или золоту
RENAMED = {"RENDER": "RNDR", "POL": "MATIC", "S": "FTM", "SKY": "MKR", "A": "EOS", "G": "GAL",
           "KAIA": "KLAY", "VAULTA": "EOS", "SYRUP": "MPL", "AWE": "STPT", "MNT": "BIT"}
VENUES = {"coinbase": "Coinbase", "bithumb": "Bithumb"}
POOL_START = pd.Timestamp("2026-12-25 12:30", tz="UTC")  # запись условий общего счёта
POOL_N, POOL_END = 60, pd.Timestamp("2027-10-31", tz="UTC")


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


def per_coin(tk: str, s: str) -> int:
    """Сколько монет в одном контракте: 1000PEPEUSDT — тысяча."""
    return {"1000": 1000, "1000000": 10**6, "1M": 10**6}.get(s.removesuffix(f"{tk}USDT"), 1)


def coinbase_first(pid: str, tries: int = 6) -> str | None:
    """Время сделки №1; если нумерация пары начинается позже — самая ранняя из найденных."""
    time.sleep(0.5)
    for after in (2, 1000, 100_000):
        x = get(f"{CB}/products/{pid}/trades?limit=1000&after={after}", tries)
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
    check_prices()


def first_trades(venue: str) -> dict[str, pd.Timestamp]:
    """Монета → первая сделка на бирже по любой её паре к доллару или воне."""
    out: dict[str, pd.Timestamp] = {}
    for pair, t in json.loads((vroot() / f"{venue}_first.json").read_text()).items():
        a, b = pair.split("-")
        tk, ts = (b, pd.Timestamp(t, tz="UTC")) if a == "KRW" else (a, pd.Timestamp(t))
        out[tk] = min(out.get(tk, ts), ts)
    return out


def venue_events(venue: str, syms: set[str], first: dict | None = None) -> list[dict]:
    """Первая сделка монеты на бирже при живом перпе Binance старше 7 дней."""
    first, out = first if first is not None else first_trades(venue), []
    for tk, t0 in first.items():
        s = perp_of(tk, syms)
        if not s or tk in BACKED or not START <= t0 <= END or RENAMED.get(tk) in first:
            continue
        q, day = u.daily_volume(s, t0), t0.floor("D")
        if min(q.get(day, 0), q.get(day - DAY, 0)) > 0 and \
                sum(1 for k, v in q.items() if k < day and v > 0) >= 7:
            out.append(dict(ann=day, t0=t0, token=tk, sym=s, venue=venue))
    return out


def price_ratio(e: dict, krw: pd.Series) -> float | None:
    """Цена на бирже к цене перпа по закрытию суток UTC после листинга. Далеко от 1 — другая монета
    с тем же тикером. krw — вон за доллар."""
    day = e["t0"].floor("D").tz_localize(None) + DAY
    time.sleep(0.5)
    if e["venue"] == "coinbase":
        a, b = f"{day:%Y-%m-%dT00:00:00Z}", f"{day:%Y-%m-%dT23:59:00Z}"
        for q in ("USD", "USDC"):
            x = get(f"{CB}/products/{e['token']}-{q}/candles?granularity=86400&start={a}&end={b}")
            if x:
                break
        px = float(x[0][4]) if x else None
    else:                                        # часовая свеча, что кончается в полночь UTC
        x = get(f"{BT}/candles/minutes/60?market=KRW-{e['token']}&count=1"
                f"&to={day + DAY + pd.Timedelta(hours=9):%Y-%m-%dT%H:%M:%S}")
        px = float(x[0]["trade_price"]) / krw[day] if x else None
    c = daily(e["sym"])["o"].get(day + DAY)
    return None if px is None or c is None else px * per_coin(e["token"], e["sym"]) / float(c)


def check_prices() -> None:
    p = vroot() / "price_check.json"
    have = json.loads(p.read_text()) if p.exists() else {}
    syms = {q.stem for q in (bm_root() / "index").glob("*.txt")}
    k = pd.read_csv(vroot() / "upbit_1d/KRW-BTC.csv", header=None, index_col=0, parse_dates=True)
    krw = k[4] / daily("BTCUSDT")["o"].shift(-1)
    todo = [e for v in VENUES for e in venue_events(v, syms)
            if f"{v}:{e['token']}" not in have]
    with ThreadPoolExecutor(6) as ex:
        for e, r in zip(todo, ex.map(lambda e: price_ratio(e, krw), todo), strict=True):
            have[f"{e['venue']}:{e['token']}"] = r
    p.write_text(json.dumps(have, indent=0))
    print("цена не сошлась:", {k: v and round(v, 3) for k, v in have.items() if not same(v)})


def same(ratio: float | None) -> bool:
    return ratio is not None and 0.75 <= ratio <= 1.33     # корейская премия бывала до 20%


def events() -> dict[str, list[dict]]:
    """События обеих бирж без тех, что ближе 8 дней к листингу той же монеты на Upbit или Binance.
    Монета вышла на обе новые биржи за 8 дней — событие остаётся у той, где раньше."""
    syms = {q.stem for q in (bm_root() / "index").glob("*.txt")}
    known = [(e["sym"], e["t0"]) for e in u.events() + sp.events("binance")]
    ok = {k for k, v in json.loads((vroot() / "price_check.json").read_text()).items() if same(v)}
    both = sorted((e for v in VENUES for e in venue_events(v, syms)
                   if f"{v}:{e['token']}" in ok), key=lambda e: e["t0"])
    out: dict[str, list[dict]] = {v: [] for v in VENUES}
    for e in both:
        old = any(s == e["sym"] and abs(t - e["t0"]) <= 8 * DAY for s, t in known)
        twin = any(x["sym"] == e["sym"] and x["venue"] != e["venue"]
                   and e["t0"] - 8 * DAY <= x["t0"] <= e["t0"] for x in both)
        if not old and not twin:
            out[e["venue"]].append(e)
    return out


def cmd_fetch(_a) -> None:
    fetch_minutes([e for v in events().values() for e in v])


def fetch_minutes(ev: list[dict]) -> None:
    calls, need = [], {}
    for e in ev:
        calls += [lambda s=e["sym"], day=day: fetch(
            f"{HOST}/daily/klines/{s}/1m/{s}-1m-{day}.zip", u.minute_file(s, day))
            for day in u.days_of(e)]
        need.setdefault(e["sym"], set()).update(u.months_of(e))
        for s in d.BASKET:
            need.setdefault(s, set()).update(d.months(e["t0"], e["t0"] + 10 * DAY))
    for s, ms in need.items():
        calls += jobs_for(s, sorted(ms))
    run_calls(calls)


def cmd_run(_a) -> None:
    read_out(events(), VENUES)


def read_out(ev: dict[str, list[dict]], names: dict[str, str]) -> None:
    """Каждая биржа читается отдельно, условие одно: net > 0 и против похожих не меньше +2.5%."""
    mk, got = Market(), []
    for v, name in names.items():
        t, ex = sp.report(mk, ev[v], name)
        dif = ex["dif"]
        print("  разница с похожими по годам:", ", ".join(
            f"{k} {g.mean():+.1%} ({len(g)})" for k, g in dif.dropna().groupby(ex["t0"].dt.year)))
        print("  ВЫВОД: " + ("подтверждает №36-Б" if t["net"].mean() > 0 and dif.mean() >= 0.025
                             else "опровергает №36-Б" if dif.mean() <= 0 else "неясно"))
        t.to_pickle(vroot() / f"trades_{v}.pkl")
        got.append(t.assign(venue=v))
    a = pd.concat(got)
    lo, hi = u.ci95(a, "net")
    print(f"\n== Обе вместе: {len(a)} сделок, net {a['net'].mean():+.2%} [95% ДИ {lo:+.2%}; "
          f"{hi:+.2%}]")


def coinbase_coins(tries: int = 6) -> dict[str, pd.Timestamp]:
    """Монета → первая сделка на Coinbase, без привязанных к доллару и золоту и без переименованных.
    Начало — слепок 25.12, дальше дописываются новые пары. Файл читают и проверка вперёд, и сборщик
    демо, поэтому он меняется целиком."""
    p = Path(os.environ.get("DATA_ROOT", "data")) / "forward" / "upbit" / "coinbase_first.json"
    have = json.loads(p.read_text()) if p.exists() else {}
    have = have or json.loads((vroot() / "coinbase_first.json").read_text())
    for x in get(f"{CB}/products", tries):
        if x["quote_currency"] in ("USD", "USDC") and x["id"] not in have:
            t = coinbase_first(x["id"], tries)
            if t:                                     # пара заведена, но сделок ещё не было — ждём
                have[x["id"]] = t
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(have, indent=0))
    tmp.replace(p)
    first: dict[str, pd.Timestamp] = {}
    for pid, t in have.items():
        tk, ts = pid.split("-")[0], pd.Timestamp(t)
        first[tk] = min(first.get(tk, ts), ts)
    return {tk: t for tk, t in first.items() if tk not in BACKED and RENAMED.get(tk) not in first}


def other_coin(tk: str, s: str, tries: int = 6) -> bool:
    """Тикер тот же, а монета другая: цена на Coinbase далеко от цены перпа."""
    x = get(f"{CB}/products/{tk}-USD/ticker", tries) or \
        get(f"{CB}/products/{tk}-USDC/ticker", tries)
    c = float(df.get(f"{df.BN}/fapi/v1/ticker/price?symbol={s}")["price"])
    return bool(x) and not same(float(x["price"]) * per_coin(tk, s) / c)


def forward_events(perps: set[str], other: list[dict]) -> list[dict]:
    """Первые сделки на Coinbase после слепка истории; other — события Upbit и Binance."""
    out = []
    for tk, t0 in sorted(coinbase_coins().items(), key=lambda x: x[1]):
        if t0 <= END:
            continue
        s, why = u.check_perp(tk, t0, perps)
        near = [e for e in other if not e["why"] and e["sym"] == s and abs(e["t0"] - t0) <= 8 * DAY]
        if not why and near:
            why = "рядом листинг на Upbit или Binance, сделка идёт там"
        if not why and other_coin(tk, s):
            why = "тот же тикер у другой монеты"
        out.append(dict(t0=t0, token=tk, sym=s, why=why))
    return out


def cmd_forward(_a) -> None:
    now, perps = pd.Timestamp.now("UTC"), df.live_perps()
    up = u.forward_events(perps)
    bn = sp.forward_events(perps, up)
    cb = forward_events(perps, up + bn)
    u.forward_table("№39-В: новых монет на Coinbase после 13.11.2026", cb, now)
    print()
    pool = [e for e in up + bn + cb if e["t0"] >= POOL_START and not e["why"]]
    t, dd = u.forward_table("Общий счёт трёх бирж с 25.12.2026",
                            sorted(pool, key=lambda e: e["t0"]), now)
    if dd >= 0.25:
        print("ДОСРОЧНО ЗАКРЫТЬ: просадка 25%")
    elif len(t) >= POOL_N or now >= POOL_END:
        print("ПОРА ПОДВОДИТЬ ИТОГ")
    else:
        print(f"итог — на {POOL_N} сделках или {POOL_END:%d.%m.%Y}")


def selftest() -> None:
    ev = events()
    for v, x in ev.items():
        t = pd.DataFrame(x)
        print(f"{VENUES[v]}: событий {len(t)}, {t.groupby(t['t0'].dt.year).size().to_dict()}")
        assert t["t0"].between(START, END).all() and not t.duplicated("token").any()
    ab = [e for x in ev.values() for e in x]
    for s in {e["sym"] for e in ab}:
        ts = sorted(e["t0"] for e in ab if e["sym"] == s)
        assert all(b - a > 8 * DAY for a, b in zip(ts, ts[1:], strict=False)), "одна волна дважды"
    print("самопроверка — OK")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    cmds = {"moments": cmd_moments, "selftest": lambda _a: selftest(), "fetch": cmd_fetch,
            "run": cmd_run, "forward": cmd_forward}
    for c in cmds:
        sub.add_parser(c)
    a = ap.parse_args()
    cmds[a.cmd](a)


if __name__ == "__main__":
    main()
