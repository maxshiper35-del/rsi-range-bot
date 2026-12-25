"""Замер №36: листинг монеты на Upbit к воне при живом перпе Binance
(docs/measurements/2026-12-25-upbit-listing.md).

  export DATA_ROOT="/Users/mac/bot ctypto/data"
  .venv/bin/python -m scripts.measure_upbit_listing selftest
  .venv/bin/python -m scripts.measure_upbit_listing fetch
  .venv/bin/python -m scripts.measure_upbit_listing run
  .venv/bin/python -m scripts.measure_upbit_listing forward

А — лонг через две полные минуты после публикации на 24 часа, стоп −15%; Б — шорт через сутки на
7 дней, стоп +30%. Вход и стоп — по худшей цене своей минуты.
forward — проверка вперёд №36-В: то же правило Б на объявлениях после 13.11.2026, лента Upbit и
публичные свечи Binance (docs/measurements/2026-12-25-upbit-short-forward.md). B заморожено.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import time
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np
import pandas as pd

from scripts import delist_forward as df
from scripts import measure_delist_short as d
from scripts.binance_metrics_fetch import HOST, fetch, run_calls
from scripts.binance_metrics_fetch import root as bm_root
from scripts.measure_listing_short import TAKER, jobs_for, load_funding
from scripts.measure_monitoring_tag import load_live
from scripts.perp_daily_fetch import dfile

DAY, MIN, HOUR = pd.Timedelta(days=1), pd.Timedelta(minutes=1), pd.Timedelta(hours=1)
SLIP = d.SLIP_THIN
MARKETS = {"KRW", "BTC", "USDT"}
SPLIT = pd.Timestamp("2026-06-15", tz="UTC")
FEED = ("https://api-manager.upbit.com/api/v1/announcements?os=web&page={page}&per_page=20"
        "&category=trade")
FWD_START = pd.Timestamp("2026-11-13 07:00:02", tz="UTC")    # последняя запись слепка истории
STABLE = d.STABLE | {"USDT", "USDE", "USD1", "RLUSD", "PYUSD", "USDS", "DAI", "EURC"}
FWD_N, FWD_END = 40, pd.Timestamp("2027-09-30", tz="UTC")


@dataclass(frozen=True)
class Trade:
    side: int                     # +1 лонг, −1 шорт
    delay: pd.Timedelta           # от первой полной минуты после публикации
    hold: pd.Timedelta
    stop: float
    plac: tuple[int, int]         # плацебо: дней до объявления, от и до
    strict: bool = True


A = Trade(1, 2 * MIN, DAY, 0.15, (60, 2))
B = Trade(-1, DAY, 7 * DAY, 0.30, (60, 8))


def tickers(title: str) -> list[str]:
    """Монеты объявления о новой паре к воне; у монеты со своими рынками без KRW — не берём."""
    if not ("신규 거래지원" in title or "디지털 자산 추가" in title) or "KRW" not in title:
        return []
    out = []
    for m in re.finditer(r"[^\s,()]+\(([A-Z0-9]{1,12})\)(\([^)]*마켓\))?", title):
        if m.group(1) in MARKETS or (m.group(2) and "KRW" not in m.group(2)):
            continue
        out.append(m.group(1))
    if not out:
        m = re.search(r"디지털 자산 추가\s*\(([^)]*)\)", title)
        out = [x for x in re.findall(r"\b([A-Z0-9]{1,12})\b", m.group(1))] if m else []
    return [x for x in out if x not in MARKETS]


def daily_volume(s: str, t: pd.Timestamp) -> dict[pd.Timestamp, float]:
    out = {}
    for k in range(3):
        f = dfile(s, (t - pd.DateOffset(months=k)).strftime("%Y-%m"))
        if f.exists():
            x = pd.read_csv(f, header=None, usecols=[0, 7])
            x = x[pd.to_numeric(x[0], errors="coerce").notna()].astype(float)
            out |= {pd.Timestamp(int(a), unit="ms", tz="UTC"): b for a, b in x.to_numpy()}
    return out


def events() -> list[dict]:
    p = d.droot().parent / "events_probe" / "probe_data" / "upbit_trade_notices.json"
    syms = {q.stem for q in (bm_root() / "index").glob("*.txt")}
    out = []
    for a in json.loads(Path(p).read_text()):
        t0 = pd.Timestamp(a["first_listed_at"]).tz_convert("UTC")
        for tk in tickers(a["title"]):
            s = next((x for x in (f"{tk}USDT", f"1000{tk}USDT", f"1000000{tk}USDT", f"1M{tk}USDT")
                      if x in syms), None)
            if not s:
                continue
            q, day = daily_volume(s, t0), t0.floor("D")
            if min(q.get(day, 0), q.get(day - DAY, 0)) > 0 and sum(
                    1 for k, v in q.items() if k < day and v > 0) >= 7:
                out.append(dict(ann=day, t0=t0, token=tk, sym=s))
    return sorted(out, key=lambda e: e["t0"])


def minute_file(s: str, day: str) -> Path:
    return bm_root() / "klines_1m_day" / s / f"{s}-1m-{day}.csv"


def days_of(e: dict) -> list[str]:
    return [(e["t0"] + k * DAY).strftime("%Y-%m-%d") for k in range(11)]


def months_of(e: dict) -> list[str]:
    return d.months(e["t0"] - 62 * DAY, e["t0"] + 10 * DAY)


def cmd_fetch(_a) -> None:
    ev, calls, need = events(), [], {}
    for e in ev:
        for day in days_of(e):
            calls.append(lambda s=e["sym"], day=day: fetch(
                f"{HOST}/daily/klines/{s}/1m/{s}-1m-{day}.zip", minute_file(s, day)))
        need.setdefault(e["sym"], set()).update(months_of(e))
        for s in d.BASKET:
            need.setdefault(s, set()).update(d.months(e["t0"], e["t0"] + 10 * DAY))
    for s, ms in need.items():
        calls += jobs_for(s, sorted(ms))
    run_calls(calls)


def load_minutes(e: dict) -> pd.DataFrame | None:
    parts = []
    for day in days_of(e):
        p = minute_file(e["sym"], day)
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


def trade(px: pd.DataFrame, fund: pd.Series, t_in: pd.Timestamp, tr: Trade, slip: float,
          tol: pd.Timedelta) -> dict | None:
    """Сделка по свечам любого шага. Строго: вход и стоп — по худшей цене своей свечи; иначе вход
    по открытию, стоп — по уровню или открытию, плюс 1%."""
    i = px.index.searchsorted(t_in)
    if i >= len(px) or px.index[i] - t_in > tol:
        return None
    t_out = t_in + tr.hold
    j = px.index.searchsorted(t_out)
    if j >= len(px) or px.index[j] - t_out > HOUR + tol:
        return None                                   # перп закрыт или конец данных
    long = tr.side > 0
    bad = "high" if long else "low"
    entry = px[bad].iloc[i] if tr.strict else px["open"].iloc[i]
    lvl = entry * (1 - tr.side * tr.stop)
    w = px.iloc[i + 1:j] if tr.strict else px.iloc[i:j]
    hit = np.flatnonzero((w["low"] <= lvl) if long else (w["high"] >= lvl))
    if len(hit):
        bar, end_t, how = w.iloc[hit[0]], w.index[hit[0]], "стоп"
        if tr.strict:
            exit_px = bar["low"] if long else bar["high"]
        else:
            exit_px = min(bar["open"], lvl) * 0.99 if long else max(bar["open"], lvl) * 1.01
    else:
        end_t, exit_px, how = px.index[j], px["open"].iloc[j], "время"
    f = fund.loc[(fund.index > t_in) & (fund.index <= end_t)]
    fr = 0.0
    if len(f):
        pf = px["close"].reindex(f.index.floor("min"), method="ffill").to_numpy()
        fr = float(-tr.side * np.nansum(f.to_numpy() * pf / entry))
    gross = tr.side * (exit_px / entry - 1)
    return dict(net=gross + fr - 2 * (TAKER + slip), gross=gross, fund=fr, how=how, t_exit=end_t)


def ci95(t: pd.DataFrame, col: str) -> tuple[float, float]:
    g = [x[col].to_numpy() for _, x in t.groupby("ann")]
    rng = np.random.default_rng(36)
    v = [np.concatenate([g[i] for i in rng.integers(0, len(g), len(g))]).mean() for _ in range(2000)]  # noqa: E501
    return float(np.percentile(v, 2.5)), float(np.percentile(v, 97.5))


def build(tr: Trade, data: list, bk: dict, full: bool = True) -> pd.DataFrame:
    rows = []
    loose = replace(tr, strict=False)
    for e, m1, h1, fu in data:
        t_in = e["t0"].ceil("min") + tr.delay
        r = trade(m1, fu, t_in, tr, SLIP, 5 * MIN)
        if r is None:
            continue
        row = dict(e, t_in=t_in, **r)
        if full:
            hr = t_in.floor("h")
            v = [trade(h1, fu, hr - k * DAY, loose, SLIP, HOUR)
                 for k in range(tr.plac[1], tr.plac[0] + 1)]
            v = [x["net"] for x in v if x is not None]
            row["plac"] = float(np.mean(v)) if len(v) >= 20 else math.nan
            mk = [trade(p, f, hr, loose, d.SLIP_BIG, HOUR) for p, f in bk.values()]
            mk = [x["net"] for x in mk if x is not None]
            row["mkt"] = float(np.mean(mk)) if mk else math.nan
        rows.append(row)
    return pd.DataFrame(rows)


def verdict(t: pd.DataFrame, tr: Trade, name: str) -> None:
    print(f"\n== {name}: событий {len(t)}, дней {t['ann'].nunique()}")
    if len(t) < 30:
        print("ИТОГ: мало событий, вывода нет")
        return
    lo, hi = ci95(t, "net")
    st = t["how"] == "стоп"
    wo5 = t.drop(t["net"].nlargest(5).index)["net"].mean()
    share = t["net"].max() / t["net"].sum() if t["net"].sum() > 0 else math.nan
    p, m = t["plac"].notna(), t["mkt"].notna()
    ex_p = (t.loc[p, "net"] - t.loc[p, "plac"]).mean()
    ex_m = (t.loc[m, "net"] - t.loc[m, "mkt"]).mean()
    y = {k: t.loc[t["t0"].dt.year == k, "net"].mean() for k in (2025, 2026)}
    print(f"  net {t['net'].mean():+.2%} на сделку ({t['net'].mean() / tr.stop:+.2f}R) [95% ДИ "
          f"{lo:+.2%}; {hi:+.2%}], медиана {t['net'].median():+.2%}, в плюсе {(t['net'] > 0).mean():.0%}")  # noqa: E501
    print(f"  цена {t['gross'].mean():+.2%}, фандинг {t['fund'].mean():+.2%}; стоп в {int(st.sum())}, "  # noqa: E501
          f"средний {t.loc[st, 'net'].mean():+.1%}, худшая {t['net'].min():+.1%}")
    print(f"  плацебо {t['plac'].mean():+.2%} (есть у {int(p.sum())}), сверх {ex_p:+.2%}; рынок "
          f"{t['mkt'].mean():+.2%}, сверх {ex_m:+.2%}; без 5 лучших {wo5:+.2%}; лучшее {share:.0%}")
    for k, g in t.groupby(t["t0"].dt.year):
        print(f"  {k}: n {len(g)}, net {g['net'].mean():+.2%}, медиана {g['net'].median():+.2%}")
    crit = {
        "1 net > 0 и нижняя граница 95% ДИ > 0": t["net"].mean() > 0 and lo > 0,
        "2 сверх плацебо > 0": ex_p > 0,
        "3 сверх рынка > 0": ex_m > 0,
        "4 без 5 лучших > 0": wo5 > 0,
        "5 лучшее событие < 30% суммы": share < 0.30,
        "6 net > 0 в 2025 и в 2026": y[2025] > 0 and y[2026] > 0,
        "7 худшая сделка не хуже −2R": t["net"].min() >= -2 * tr.stop,
    }
    for k, v in crit.items():
        print(f"  {'✓' if v else '✗'} {k}")
    print(f"ИТОГ: {'КАНДИДАТ' if all(crit.values()) else 'не кандидат'}")


def line(name: str, t: pd.DataFrame) -> None:
    if not len(t):
        print(f"  {name:34s} n 0")
        return
    lo, hi = ci95(t, "net")
    print(f"  {name:34s} n {len(t)}, net {t['net'].mean():+.2%} [{lo:+.2%}; {hi:+.2%}], медиана "
          f"{t['net'].median():+.2%}, стопов {(t['how'] == 'стоп').mean():.0%}")


def cmd_run(_a) -> None:
    ev = events()
    allm = sorted({m for e in ev for m in d.months(e["t0"], e["t0"] + 10 * DAY)})
    bk = {}
    for s in d.BASKET:
        px = load_live(s, allm)
        if px is not None:
            bk[s] = (px, load_funding(s, allm))
    data = []
    for e in ev:
        m1, h1 = load_minutes(e), load_live(e["sym"], months_of(e))
        if m1 is not None and h1 is not None:
            data.append((e, m1, h1, load_funding(e["sym"], months_of(e))))
    print(f"событий {len(ev)}, с минутными свечами {len(data)}")
    a, b = build(A, data, bk), build(B, data, bk)
    a.to_pickle(d.droot() / "trades_upbit_a.pkl")
    b.to_pickle(d.droot() / "trades_upbit_b.pkl")
    verdict(a, A, "36-А, лонг через 2 минуты")
    verdict(b, B, "36-Б, шорт через сутки")

    print("\n== Описательно, не критерий")
    jump, day1 = [], {}
    for e, m1, _, _ in data:
        t = e["t0"].ceil("min")
        i, j, k = (m1.index.searchsorted(x) for x in (t - MIN, t + 2 * MIN, t + DAY))
        if k < len(m1):
            jump.append(m1["open"].iloc[j] / m1["open"].iloc[i] - 1)
            day1[(e["token"], e["t0"])] = m1["open"].iloc[k] / m1["open"].iloc[i] - 1
    q = np.percentile(jump, [25, 50, 75])
    print(f"  ход за минуту публикации и две полные минуты: медиана {q[1]:+.1%}, квартили {q[0]:+.1%} / "  # noqa: E501
          f"{q[2]:+.1%}; за сутки от публикации: медиана {np.median(list(day1.values())):+.1%}")
    for n in (0, 1, 2, 5, 15, 60):
        line(f"лонг через {n} мин, по открытию",
             build(replace(A, delay=n * MIN, strict=False), data, bk, full=False))
    for n in (1, 6, 24, 48):
        line(f"шорт через {n} ч, по открытию",
             build(replace(B, delay=n * HOUR, strict=False), data, bk, full=False))
    line("шорт, рост за сутки > 20%",
         b[[day1.get((r.token, r.t0), 0) > 0.20 for r in b.itertuples()]])
    for nm, t in (("лонг", a), ("шорт", b)):
        line(f"{nm} до 15.06.2026", t[t["t0"] < SPLIT])
        line(f"{nm} после 15.06.2026", t[t["t0"] >= SPLIT])


def feed(page: int) -> list[dict]:
    """Страница ленты Upbit. Запрос через curl: клиентам urllib Cloudflare биржи отвечает 429."""
    r = subprocess.run(["curl", "-sS", "-m", "20", "-H", "Accept: application/json",
                        FEED.format(page=page)], capture_output=True, text=True, check=True)
    return json.loads(r.stdout)["data"]["notices"]


def forward_notices() -> list[dict]:
    """Объявления после слепка. Каждое хранится таким, каким увидено впервые: время публикации
    задним числом не меняется."""
    p = Path(os.environ.get("DATA_ROOT", "data")) / "forward" / "upbit" / "notices.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    kept = {x["id"]: x for x in json.loads(p.read_text())} if p.exists() else {}
    for page in range(1, 60):
        rows = feed(page)
        fresh = [x for x in rows if pd.Timestamp(x["first_listed_at"]) > FWD_START]
        new = [x for x in fresh if x["id"] not in kept]
        for x in new:
            kept[x["id"]] = {k: x[k] for k in ("id", "title", "first_listed_at")}
        if not rows or not new:
            break
        time.sleep(5)
    p.write_text(json.dumps(list(kept.values()), ensure_ascii=False, indent=0))
    return sorted(kept.values(), key=lambda x: x["first_listed_at"])


def day_candles(s: str, t0: pd.Timestamp) -> pd.DataFrame:
    ms = int((t0.floor("D") - 14 * DAY).timestamp() * 1000)
    k = df.get(f"{df.BN}/fapi/v1/klines?symbol={s}&interval=1d&startTime={ms}&limit=16")
    x = pd.DataFrame([(int(r[0]), float(r[7])) for r in k], columns=["t", "qv"])
    return x.set_index(pd.to_datetime(x["t"], unit="ms", utc=True))


def check_perp(tk: str, t0: pd.Timestamp, perps: set[str]) -> tuple[str | None, str]:
    """(перп Binance, причина отказа): живой в день объявления и накануне, старше 7 дней."""
    s = next((x for x in (f"{tk}USDT", f"1000{tk}USDT", f"1000000{tk}USDT", f"1M{tk}USDT")
              if x in perps), None)
    if not s:
        return None, "нет перпа Binance"
    q, day = day_candles(s, t0)["qv"], t0.floor("D")
    ok = (q[q.index < day] > 0).sum() >= 7 and min(q.get(day, 0), q.get(day - DAY, 0)) > 0
    return s, "" if ok else "перп моложе 7 дней или не торговался"


def forward_events(perps: set[str]) -> list[dict]:
    out = []
    for a in forward_notices():
        t0 = pd.Timestamp(a["first_listed_at"]).tz_convert("UTC")
        for tk in tickers(a["title"]):
            if tk not in STABLE:
                s, why = check_perp(tk, t0, perps)
                out.append(dict(t0=t0, token=tk, sym=s, why=why))
    return out


def similar(e: dict) -> float | None:
    """Монета минус похожие по обороту: 7 дней с первой полуночи после 19 часов, без стопа. Только
    когда вышли месячные архивы."""
    from scripts import verify_upbit_listing as v
    from scripts.measure_trend_basket import symbols
    day = e["t0"].tz_localize(None).normalize()
    a, b = day + 2 * DAY, day + 9 * DAY
    if not hasattr(similar, "pool"):
        have = {s: v.read_daily(s) for s in symbols()}
        similar.pool = {s: (x["qv"], v.open_of(s), v.day_funding(s)) for s, x in have.items()
                        if x is not None and x.index[-1] >= FWD_START.tz_localize(None)}
    pool = similar.pool
    if e["sym"] not in pool or b not in pool[e["sym"]][1].index:
        return None

    def move(s: str) -> float:
        _, o, f = pool[s]
        if a not in o.index or b not in o.index:
            return math.nan
        return 1 - o[b] / o[a] + float(f[(f.index >= a) & (f.index < b)].sum())

    base = pool[e["sym"]][0].get(day - DAY, 0)
    near = {x["sym"] for x in similar.events if abs((x["t0"] - e["t0"]).days) <= 10}
    peers = [move(s) for s, (q, _, _) in pool.items()
             if s not in near and base / 2 <= q.get(day - DAY, 0) <= base * 2]
    return move(e["sym"]) - float(np.nanmean(peers)) if peers else None


def cmd_forward(_a) -> None:
    now = pd.Timestamp.now("UTC")
    ev = forward_events(df.live_perps())
    t, dd = forward_table("№36-В: объявлений о паре к воне после 13.11.2026", ev, now)
    if dd >= 0.20:
        print("ДОСРОЧНО ЗАКРЫТЬ: просадка 20%")
    elif len(t) >= FWD_N or now >= FWD_END:
        print("ПОРА ПОДВОДИТЬ ИТОГ")
    else:
        print(f"итог — на {FWD_N} сделках или {FWD_END:%d.%m.%Y}")


def forward_table(title: str, ev: list[dict], now: pd.Timestamp) -> tuple[pd.DataFrame, float]:
    """Сделки правила Б по событиям; -> (закрытые, просадка при 10% капитала на сделку)."""
    similar.events = [e for e in ev if not e["why"]]
    rows = []
    print(f"{title} — {len(ev)}, по правилу {len(similar.events)}")
    for e in ev:
        t_in = e["t0"].ceil("min") + B.delay
        head = f"  {e['t0']:%d.%m %H:%M} {e['token']:9s}"
        if e["why"]:
            print(f"{head} не берём: {e['why']}")
            continue
        end = min(now, t_in + B.hold + HOUR)
        if t_in >= now:
            print(f"{head} вход {t_in:%d.%m %H:%M} UTC")
            continue
        m1 = df.klines_1m(e["sym"], t_in - HOUR, end)
        m1 = m1[m1["vol"] > 0]
        fu = df.funding(e["sym"], t_in, end)
        r = trade(m1, fu, t_in, B, SLIP, 5 * MIN)
        if r is None:                                  # ещё открыта: сработал ли уже стоп
            part = replace(B, hold=(m1.index[-1] - t_in).floor("min"))
            r = trade(m1, fu, t_in, part, SLIP, 5 * MIN)
            if r is None or r["how"] != "стоп":
                now_net = "" if r is None else f", сейчас {r['net']:+.1%}"
                print(f"{head} открыта до {t_in + B.hold:%d.%m %H:%M} UTC{now_net}")
                continue
        ex = similar(e)
        rows.append(dict(e, ex=ex, **r))
        vs = f", против похожих {ex:+.1%}" if ex is not None else ""
        print(f"{head} {r['net']:+.1%} ({r['how']}; цена {r['gross']:+.1%}, фандинг "
              f"{r['fund']:+.1%}){vs}")
    if not rows:
        print("закрытых сделок пока нет")
        return pd.DataFrame(), 0.0
    t = pd.DataFrame(rows).sort_values("t_exit")
    eq = (1 + 0.10 * t["net"]).cumprod()
    dd = float((1 - eq / eq.cummax().clip(lower=1.0)).max())
    x = t["ex"].dropna().astype(float)
    print(f"закрыто {len(t)}: в среднем {t['net'].mean():+.2%}, медиана {t['net'].median():+.2%}, "
          f"в плюсе {(t['net'] > 0).mean():.0%}; по 10% на сделку {eq.iloc[-1] - 1:+.1%}, просадка "
          f"{dd:.1%}")
    if len(x):
        print(f"против похожих монет: {x.mean():+.2%} (сделок {len(x)}, нужно не меньше +2.5%)")
    return t, dd


def selftest() -> None:
    assert tickers("만트라(MANTRA) 거래지원 종료 안내 (12/14 15:00)") == []
    assert tickers("생텀(SANC) 신규 거래지원 안내 (KRW, BTC, USDT 마켓)") == ["SANC"]
    assert tickers("닐리온(NIL) KRW 마켓 디지털 자산 추가") == ["NIL"]
    assert tickers("KRW, BTC 마켓 디지털 자산 추가 (ALT, PYTH)") == ["ALT", "PYTH"]
    assert tickers("오아시스(OAS) 신규 거래지원 안내 (BTC, USDT 마켓)") == [], "без воны"
    assert tickers("셀레스티아(TIA)(KRW, BTC, USDT 마켓), 아이오넷(IO)(BTC, USDT 마켓) 신규 거래지원 "  # noqa: E501
                   "안내 (주문 타입 제한 관련 안내)") == ["TIA"], "IO без воны"
    assert tickers("카이아(KAIA) 신규 거래지원 안내 (KRW, BTC, USDT 마켓) (KAIA/BTC 초기 매수 제한 "
                   "안내)") == ["KAIA"]
    ix = pd.date_range("2025-01-01", periods=60 * 24 * 3, freq="min", tz="UTC")
    p = np.linspace(100, 110, len(ix))
    px = pd.DataFrame(dict(open=p, high=p + 1, low=p - 1, close=p, vol=1.0), index=ix)
    fu = pd.Series(0.001, index=ix[::480])
    r = trade(px, fu, ix[10], A, 0.001, 5 * MIN)
    assert math.isclose(r["gross"], p[10 + 1440] / (p[10] + 1) - 1) and r["fund"] < 0, "лонг платит"
    r = trade(px, fu, ix[10], replace(B, hold=DAY), 0.001, 5 * MIN)
    assert math.isclose(r["gross"], 1 - p[10 + 1440] / (p[10] - 1)) and r["fund"] > 0, "шорт получает"  # noqa: E501
    q = px.copy()
    q.iloc[500, 2] = 60.0
    r = trade(q, fu, ix[10], A, 0.001, 5 * MIN)
    assert r["how"] == "стоп" and math.isclose(r["gross"], 60 / (p[10] + 1) - 1), "худшая цена минуты"  # noqa: E501
    q.iloc[10, 2] = 1.0
    r = trade(q, fu, ix[10], A, 0.001, 5 * MIN)
    assert r["t_exit"] == ix[500], "минута входа стопом не считается: что было раньше, неизвестно"
    print("самопроверка — OK")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c in ("fetch", "run", "forward", "selftest"):
        sub.add_parser(c)
    a = ap.parse_args()
    {"fetch": cmd_fetch, "run": cmd_run, "forward": cmd_forward,
     "selftest": lambda _a: selftest()}[a.cmd](a)


if __name__ == "__main__":
    main()
