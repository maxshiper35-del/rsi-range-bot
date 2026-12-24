"""Факты для оповещений бота о делистингах и метках Binance (описание, не замер стратегии;
docs/measurements/2026-12-25-event-facts.md). Числа отсюда стоят в app/brain/exchange_events.py.

  DATA_ROOT="/Users/mac/bot ctypto/data" .venv/bin/python -m scripts.measure_event_facts

Метки: доля монет, получивших «Binance Will Delist» за 180 дней после метки, и срок. Делистинги:
что было с ценой перпа от первого часа не раньше 60 мин после публикации до конца его торгов — те
же события и та же проверка живого рынка, что в №27–№28. Конец торгов — последняя минута с
объёмом: фьючерс Binance закрывает раньше спота, а архив дальше отдаёт плоские свечи.
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd

from app.brain.exchange_events import parse_title
from scripts import measure_delist_short as d
from scripts import measure_delist_short_1m as m
from scripts.measure_listing_short import load_1h

FEED = "cms_161_49_2026-12-25.json"
WINDOW = 180


def _at(a: dict) -> pd.Timestamp:
    return pd.Timestamp(int(a["t"]), unit="ms", tz="UTC")


def tags(feed: dict) -> list[tuple[str, pd.Timestamp]]:
    out = []
    for a in {x["code"]: x for v in feed.values() for x in v}.values():
        ev = parse_title(a["title"])
        if ev and ev["kind"] == "tag":
            out += [(tk, _at(a)) for tk in ev["coins"]]
    return sorted(out, key=lambda x: x[1])


def delists(feed: dict) -> dict[str, list[pd.Timestamp]]:
    out: dict[str, list] = {}
    for a in feed["161"]:
        ev = parse_title(a["title"])
        if ev and ev["kind"] == "delist":
            for tk in ev["coins"]:
                out.setdefault(tk, []).append(_at(a))
    return out


def main() -> None:
    feed = json.loads((d.droot() / FEED).read_text())
    now = max(_at(a) for a in feed["49"])
    tg, dl = tags(feed), delists(feed)
    old = [(tk, t) for tk, t in tg if (now - t).days >= WINDOW]
    days = [min(((x - t).total_seconds() / 86400 for x in dl.get(tk, []) if x >= t), default=np.nan)
            for tk, t in old]
    hit = [x for x in days if x <= WINDOW]
    print(f"меток (монета × статья): {len(tg)}, с {tg[0][1].date()}; "
          f"старше {WINDOW} дней: {len(old)}")
    print(f"  делистинг объявлен за {WINDOW} дней: {len(hit)} = {len(hit) / len(old):.0%}, "
          f"медиана {np.median(hit):.0f} дн; когда-либо: {np.isfinite(days).sum()} = "
          f"{np.isfinite(days).mean():.0%}")
    first = {tk: t for tk, t in reversed(tg)}
    rec = [(tk, x) for tk, v in dl.items() for x in v if x >= pd.Timestamp("2025-01-01", tz="UTC")]
    pre = sum(1 for tk, x in rec if tk in first and first[tk] <= x)
    print(f"  делистингов с 2025: {len(rec)}, метка была раньше: {pre} = {pre / len(rec):.0%}")
    print("  последние метки:", ", ".join(f"{tk} {t:%d.%m}" for tk, t in tg[-8:]))

    rows = []
    for e in d.events():
        m1 = m.load_1m(e["sym"], m.ev_months_1m(e))
        t_in = (e["t0"] + d.DELAY).ceil("h")
        px = load_1h(e["sym"], d.ev_months(e))
        if m1 is None or px is None or not m.alive(m1, t_in):
            continue
        w = px.loc[t_in:e["t_delist"]]
        if not len(w) or w.index[0] != t_in or w.index[-1] != e["t_delist"]:
            continue
        mw = m1.loc[t_in:e["t_delist"]]
        last = mw.index[mw["vol"] > 0][-1]
        p0, p1 = w["open"].iloc[0], mw["close"].loc[last]
        before = px["open"].get(e["t0"].floor("h"), np.nan)
        rows.append(dict(token=e["token"], ann=e["ann"], t0=e["t0"], chg=p1 / p0 - 1,
                         spike=mw["high"].loc[:last].max() / p0 - 1, first=p0 / before - 1,
                         fut=(last - e["t0"]).total_seconds() / 86400,
                         spot=(e["t_delist"] - e["t0"]).total_seconds() / 86400))
    t = pd.DataFrame(rows)
    print(f"\nделистинги с живым перпом: {len(t)} монет, {t['ann'].nunique()} объявлений, "
          f"{t['t0'].min().date()} … {t['t0'].max().date()}")
    print(f"  час публикации → вход (через 1–2 ч): медиана {t['first'].median():+.0%}")
    print(f"  дальше до закрытия фьючерса: ниже — {(t['chg'] < 0).sum()} из {len(t)} "
          f"({(t['chg'] < 0).mean():.0%}), медиана {t['chg'].median():+.0%}, "
          f"квартили {t['chg'].quantile(.25):+.0%} / {t['chg'].quantile(.75):+.0%}")
    print(f"  по дороге подскочила на 30%+: {(t['spike'] >= 0.3).sum()} из {len(t)}; самый большой "
          f"скачок: {t.loc[t['spike'].idxmax(), 'token']} ×{t['spike'].max() + 1:.0f}")
    for k, what in (("fut", "закрытия фьючерса"), ("spot", "снятия со спота")):
        print(f"  дней от публикации до {what}: {t[k].min():.0f}–{t[k].max():.0f}, "
              f"медиана {t[k].median():.0f}")
    print(f"  фьючерс закрыт раньше спота больше чем за сутки: "
          f"{(t['spot'] - t['fut'] > 1).sum()} из {len(t)}")


if __name__ == "__main__":
    main()
