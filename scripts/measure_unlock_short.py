"""Замер №34: шорт перед разлоком токенов у команды и инвесторов
(docs/measurements/2026-12-25-unlock-short.md).

  export DATA_ROOT="/Users/mac/bot ctypto/data"
  .venv/bin/python -m scripts.measure_unlock_short selftest
  .venv/bin/python -m scripts.measure_unlock_short events
  .venv/bin/python -m scripts.measure_unlock_short run

События — расписания DefiLlama (слепок 14.11.2026): день, когда команде и инвесторам разом
открывается не меньше 2% токенов в обращении. Шорт перпа Binance с полуночи за 7 дней до полуночи
через 2 дня после, стоп +30%. Дневные свечи: вход и выход — ровно в полночь UTC.
"""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from dataclasses import dataclass, replace

import numpy as np
import pandas as pd

from scripts.binance_metrics_fetch import root as bm_root
from scripts.measure_trend_basket import symbols
from scripts.verify_upbit_listing import COST, DAY, day_funding

WEEK = 7 * 86400
SHARE = 2.0                       # % от обращения
AGE = 30                          # дней истории перпа до входа
START, END = pd.Timestamp("2021-06-01"), pd.Timestamp("2026-11-30")
INSIDERS = {"insiders", "privateSale"}


@dataclass(frozen=True)
class Rule:
    before: int = 7
    after: int = 2
    stop: float = 0.30


RULE = Rule()


def unlocks(d: dict) -> list[tuple[int, float, float]]:
    """(время, токены команды и инвесторов, в обращении до этого момента) по расписанию.
    Категория noncirculating (казна, резервы) обращением не считается."""
    cliffs, flows = defaultdict(lambda: [0.0, 0.0]), []
    open_flow: dict[tuple, tuple[int, float, int]] = {}
    for e in sorted(d.get("unlockEvents") or [], key=lambda x: x["timestamp"]):
        t = int(e["timestamp"])
        for a in e.get("cliffAllocations") or []:
            if a["category"] != "noncirculating":
                cliffs[t][0] += a["amount"]
                cliffs[t][1] += a["amount"] if a["category"] in INSIDERS else 0.0
        for a in e.get("linearAllocations") or []:
            if a["category"] == "noncirculating":
                continue
            k = (a["recipient"], a["category"])
            if k in open_flow:
                t0, rate, end = open_flow.pop(k)
                flows.append((t0, min(t, end), rate))
            if a.get("newRatePerWeek"):
                open_flow[k] = (t, a["newRatePerWeek"] / WEEK, int(a.get("endTimestamp") or 4e9))
    flows += list(open_flow.values())
    flows = [(t0, end, r) if isinstance(r, float) and end > 1e6 else (t0, r, end)
             for t0, end, r in flows]
    out, given = [], 0.0
    for t in sorted(cliffs):
        lin = sum(r * max(0, min(t, e) - s) for s, e, r in flows)
        out.append((t, cliffs[t][1], given + lin))
        given += cliffs[t][0]
    return out


def daily(s: str) -> pd.DataFrame:
    rows = []
    for f in sorted((bm_root() / "klines_1d" / s).glob("*.csv")):
        for ln in f.read_text().splitlines():
            v = ln.split(",")
            if v[0].isdigit() and float(v[7]) > 0:
                rows.append((int(v[0]), float(v[1]), float(v[2]), float(v[7])))
    x = pd.DataFrame(rows, columns=["t", "o", "h", "qv"]).drop_duplicates("t").sort_values("t")
    return x.set_index(pd.to_datetime(x["t"], unit="ms").dt.normalize())


def events(share: float = SHARE, insiders: bool = True) -> list[dict]:
    """Дни разлока с живым перпом; несколько разлоков одного дня складываются."""
    probe = bm_root().parent / "events_probe" / "probe_data"
    tick = {c["id"]: c["symbol"].upper() for c in json.loads((probe / "cg_list.json").read_text())}
    perps = set(symbols())
    out = []
    for f in sorted((probe / "emissions_compact").glob("*.json")):
        d = json.loads(f.read_text())
        tk = tick.get(d.get("gecko_id") or "")
        s = next((x for x in (f"{tk}USDT", f"1000{tk}USDT", f"1000000{tk}USDT", f"1M{tk}USDT")
                  if x in perps), None)
        if not s:
            continue
        by: dict[pd.Timestamp, list[float]] = {}
        for t, ins, circ in unlocks(d) if insiders else all_cliffs(d):
            day = pd.Timestamp(t, unit="s").normalize()
            if circ > 0 and START <= day <= END:
                x = by.setdefault(day, [0.0, circ])
                x[0] += ins
        out += [dict(day=k, sym=s, slug=d["slug"], share=100 * a / c) for k, (a, c) in by.items()
                if 100 * a / c >= share]
    return sorted(out, key=lambda e: (e["day"], e["sym"]))


def all_cliffs(d: dict) -> list[tuple[int, float, float]]:
    x = json.loads(json.dumps(d))
    for e in x.get("unlockEvents") or []:
        for a in e.get("cliffAllocations") or []:
            if a["category"] != "noncirculating":
                a["category"] = "insiders"
    return unlocks(x)


def short(px: pd.DataFrame, fund: pd.Series, a: pd.Timestamp, b: pd.Timestamp,
          stop: float | None) -> dict | None:
    """Шорт с открытия дня a до открытия дня b. Стоп — по максимуму дня, исполнение на 1% хуже."""
    if a not in px.index or b not in px.index or (px.index < a).sum() < AGE:
        return None
    w = px[(px.index >= a) & (px.index < b)]
    e, out, last, how = w["o"].iloc[0], px["o"][b], b - DAY, "время"
    if stop is not None:
        hit = np.flatnonzero(w["h"].to_numpy() >= e * (1 + stop))
        if len(hit):
            k = hit[0]
            out, last, how = max(w["o"].iloc[k], e * (1 + stop)) * 1.01, w.index[k], "стоп"
    f = float(fund[(fund.index >= a) & (fund.index <= last)].sum())
    return dict(net=1 - out / e + f - COST, gross=1 - out / e, fund=f, how=how)


class Market:
    """Цены, фандинг и оборот всех перпов; читаются один раз."""

    def __init__(self) -> None:
        self.px = {s: daily(s) for s in symbols()}
        self.px = {s: x for s, x in self.px.items() if len(x) > AGE}
        self.fund = {s: day_funding(s) for s in self.px}
        days = pd.date_range("2021-01-01", END)
        self.o = pd.DataFrame({s: x["o"] for s, x in self.px.items()}).reindex(days)
        self.qv = pd.DataFrame({s: x["qv"] for s, x in self.px.items()}).reindex(days)
        f = pd.DataFrame(self.fund)
        f.index = pd.to_datetime(f.index)
        self.cf = f.reindex(index=days, columns=self.o.columns).fillna(0.0).cumsum()

    def raw(self, a: pd.Timestamp, b: pd.Timestamp, names: list[str]) -> pd.Series:
        """Шорт без стопа и издержек: цена и фандинг."""
        return (1 - self.o.loc[b, names] / self.o.loc[a, names]
                + self.cf.loc[b - DAY, names] - self.cf.loc[a - DAY, names])


def build(mk: Market, ev: list[dict], r: Rule, full: bool = True) -> pd.DataFrame:
    rows, busy = [], {}
    windows = defaultdict(list)
    for e in ev:
        windows[e["sym"]].append((e["day"] - r.before * DAY, e["day"] + r.after * DAY))
    for e in ev:
        s, a, b = e["sym"], e["day"] - r.before * DAY, e["day"] + r.after * DAY
        if s not in mk.px or busy.get(s, START) > a or b > END:
            continue
        t = short(mk.px[s], mk.fund[s], a, b, r.stop)
        if t is None:
            continue
        busy[s] = b
        row = dict(e, a=a, b=b, **t)
        if full:
            q = mk.qv.loc[a - DAY]
            near = {x for x, ws in windows.items() if any(u < b and v > a for u, v in ws)}
            pool = [x for x in q.index[(q >= q[s] / 2) & (q <= q[s] * 2)] if x not in near]
            own = mk.raw(a, b, [s])[s]
            row["peers"] = own - float(mk.raw(a, b, pool).mean()) if pool else np.nan
            v = []
            for k in range(-60, 61):
                u, w = a + k * DAY, b + k * DAY
                if w <= END and not any(u < y and w > x for x, y in windows[s]):
                    z = short(mk.px[s], mk.fund[s], u, w, r.stop)
                    v += [z["net"]] if z else []
            row["plac"] = float(np.mean(v)) if len(v) >= 10 else np.nan
        rows.append(row)
    return pd.DataFrame(rows)


def ci(v: pd.Series, by: pd.Series, q: float = 5) -> tuple[float, float]:
    g = [x.to_numpy() for _, x in v.dropna().groupby(by)]
    rng = np.random.default_rng(34)
    b = [np.concatenate([g[i] for i in rng.integers(0, len(g), len(g))]).mean()
         for _ in range(2000)]
    return float(np.percentile(b, q)), float(np.percentile(b, 100 - q))


def cmd_events(_a) -> None:
    ev = events()
    have = {s: daily(s).index for s in {e["sym"] for e in ev}}
    ok = [e for e in ev if (have[e["sym"]] < e["day"] - 7 * DAY).sum() >= AGE
          and e["day"] in have[e["sym"]]]
    t = pd.DataFrame(ok)
    print(f"разлоков команде и инвесторам от {SHARE:.0f}% обращения: {len(ev)}, с живым перпом "
          f"{len(t)}, монет {t['sym'].nunique()}")
    print("по годам:", t.groupby(t["day"].dt.year).size().to_dict())
    print("доля обращения: медиана {:.1f}%, 90-й процентиль {:.1f}%".format(
        t["share"].median(), t["share"].quantile(0.9)))
    for s, g in t.groupby("sym"):
        print(f"  {s:16s} {g['slug'].iloc[0]:28s} n {len(g):2d} {g['day'].min():%Y-%m} … "
              f"{g['day'].max():%Y-%m}, доля {g['share'].median():.1f}%")


def line(name: str, t: pd.DataFrame) -> None:
    lo, hi = ci(t["net"], t["sym"])
    print(f"  {name:38s} n {len(t):3d}, монет {t['sym'].nunique():2d}, net {t['net'].mean():+.2%} "
          f"[{lo:+.2%}; {hi:+.2%}], медиана {t['net'].median():+.2%}")


def cmd_run(_a) -> None:
    mk = Market()
    ev = events()
    t = build(mk, ev, RULE)
    t.to_pickle(bm_root().parent / "events_probe" / "trades_unlock.pkl")
    wk = t["a"].dt.to_period("W")
    c1, c2 = ci(t["net"], t["sym"]), ci(t["net"], wk)
    st = t["how"] == "стоп"
    wo5 = t.drop(t["net"].nlargest(5).index)["net"].mean()
    tot = t["net"].sum()
    top = t.groupby("sym")["net"].sum().max() / tot if tot > 0 else np.nan
    y = {k: t.loc[t["day"].dt.year == k, "net"].mean() for k in (2025, 2026)}
    pl = (t["net"] - t["plac"]).dropna()
    print(f"сделок {len(t)}, монет {t['sym'].nunique()}, недель {wk.nunique()}")
    print(f"  net {t['net'].mean():+.2%} [90% ДИ по монетам {c1[0]:+.2%}; {c1[1]:+.2%}, по неделям "
          f"{c2[0]:+.2%}; {c2[1]:+.2%}], медиана {t['net'].median():+.2%}, в плюсе "
          f"{(t['net'] > 0).mean():.0%}")
    print(f"  цена {t['gross'].mean():+.2%}, фандинг {t['fund'].mean():+.2%}; стоп в {int(st.sum())}, "  # noqa: E501
          f"худшая {t['net'].min():+.1%}")
    p1 = ci(t["peers"], t["sym"])
    print(f"  сверх похожих монет {t['peers'].mean():+.2%} [{p1[0]:+.2%}; {p1[1]:+.2%}]; сверх той же "  # noqa: E501
          f"монеты в другие дни {pl.mean():+.2%} (n {len(pl)}); без 5 лучших {wo5:+.2%}; главная "
          f"монета {top:.0%} суммы")
    for k, g in t.groupby(t["day"].dt.year):
        print(f"  {k}: n {len(g)}, net {g['net'].mean():+.2%}, сверх похожих {g['peers'].mean():+.2%}")  # noqa: E501
    crit = {
        "1 net > 0, обе нижние границы 90% ДИ > 0": t["net"].mean() > 0 and min(c1[0], c2[0]) > 0,
        "2 сверх той же монеты в другие дни > 0": pl.mean() > 0,
        "3 сверх похожих монет > 0": t["peers"].mean() > 0,
        "4 без 5 лучших > 0": wo5 > 0,
        "5 ни одна монета не даёт 30% суммы": top < 0.30,
        "6 net > 0 в 2025 и в 2026": y[2025] > 0 and y[2026] > 0,
        "7 худшая сделка не хуже −2R": t["net"].min() >= -2 * RULE.stop,
    }
    for k, v in crit.items():
        print(f"  {'✓' if v else '✗'} {k}")
    print(f"ИТОГ: {'КАНДИДАТ' if all(crit.values()) else 'не кандидат'}")

    print("\n== Описательно, не критерий")
    for nm, r in (("−30 … +14 дней", Rule(30, 14)), ("−14 … +2", Rule(14, 2)),
                  ("−3 … +2", Rule(3, 2)), ("0 … +7", Rule(0, 7)),
                  ("−7 … +2 без стопа", replace(RULE, stop=9.0))):
        line(nm, build(mk, ev, r, full=False))
    for sh in (1.0, 5.0):
        line(f"порог {sh:.0f}% обращения", build(mk, events(sh), RULE, full=False))
    line("любой разлок от 2%, не только свои", build(mk, events(SHARE, False), RULE, full=False))
    first = t.groupby("sym")["day"].transform("min") == t["day"]
    line("первый такой разлок монеты", t[first])
    line("следующие", t[~first])


def selftest() -> None:
    d = dict(unlockEvents=[
        dict(timestamp=0, cliffAllocations=[dict(category="airdrop", amount=100.0)],
             linearAllocations=[dict(recipient="x", category="staking", previousRatePerWeek=0,
                                     newRatePerWeek=10.0, endTimestamp=10 * WEEK)]),
        dict(timestamp=WEEK, cliffAllocations=[dict(category="insiders", amount=5.0),
                                               dict(category="noncirculating", amount=500.0)],
             linearAllocations=[]),
        dict(timestamp=3 * WEEK, cliffAllocations=[dict(category="privateSale", amount=7.0)],
             linearAllocations=[])])
    u = unlocks(d)
    assert [x[1] for x in u] == [0.0, 5.0, 7.0]
    assert np.allclose([x[2] for x in u], [0.0, 110.0, 135.0]), u
    ix = pd.date_range("2025-01-01", periods=80)
    px = pd.DataFrame(dict(o=np.linspace(100, 60, 80), h=np.linspace(101, 61, 80)), index=ix)
    fu = pd.Series(0.001, index=ix)
    r = short(px, fu, ix[40], ix[49], 0.30)
    assert np.isclose(r["gross"], 1 - px["o"].iloc[49] / px["o"].iloc[40])
    assert np.isclose(r["fund"], 0.009) and r["how"] == "время"
    px.iloc[45, 1] = 200.0
    r = short(px, fu, ix[40], ix[49], 0.30)
    assert r["how"] == "стоп" and np.isclose(r["gross"], 1 - 1.3 * 1.01)
    assert np.isclose(r["fund"], 0.006), "фандинг — по день стопа"
    assert short(px, fu, ix[10], ix[19], 0.30) is None, "перп моложе 30 дней"
    print("самопроверка — OK")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c in ("events", "run", "selftest"):
        sub.add_parser(c)
    a = ap.parse_args()
    {"events": cmd_events, "run": cmd_run, "selftest": lambda _a: selftest()}[a.cmd](a)


if __name__ == "__main__":
    main()
