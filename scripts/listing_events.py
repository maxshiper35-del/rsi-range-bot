"""Сборщик событий замера №36-Д: листинги Upbit (пара к воне), спота Binance и Coinbase у монет,
чей перп Binance уже торгуется (docs/measurements/2026-12-25-listing-demo.md).

У Coinbase ленты объявлений нет: событие — первая сделка монеты на бирже, как в замере №39.

Своего автозапуска нет: раз в час его вызывает сборщик №30 (scripts/delist_forward.py poll). Вход по
правилу — через сутки после публикации, часового опроса хватает с запасом. События пишутся в
listing_events.jsonl рядом с событиями №30, сделки по ним ведёт scripts/delist_demo.py.

Правило и отбор монет — те же, что в проверках вперёд №36-В, №38 и №39-В (measure_upbit_listing.py,
measure_spot_listing.py, measure_venue_listing.py). В сами проверки этот файл не входит: ленты они
читают сами.

Только публичное чтение, без ключей и ордеров.
"""
from __future__ import annotations

import fcntl
import json

import pandas as pd

from scripts import delist_forward as df
from scripts import measure_delist_short as d
from scripts import measure_spot_listing as sp
from scripts import measure_upbit_listing as u
from scripts import measure_venue_listing as vl

EVENTS = "listing_events.jsonl"
EVERY = pd.Timedelta(minutes=55)     # сборщик №30 ходит раз в 5 минут — выходит раз в час
SILENT = pd.Timedelta(hours=12)      # лента не читается дольше — сообщение админам
NEAR = pd.Timedelta(days=8)          # листинг той же монеты на другой бирже — не новая сделка
NAMES = {"upbit": "Upbit", "binance": "Binance", "coinbase": "Coinbase"}
BINANCE = d.CMS.replace("catalogId=161", "catalogId=48")


def _ms(t: pd.Timestamp) -> int:
    return int(t.timestamp() * 1000)


def read_feed(src: str) -> list[tuple[str, str, pd.Timestamp]]:
    """Первая страница ленты: [(id, заголовок, время публикации)]. У Coinbase — все монеты биржи,
    вместо заголовка тикер, вместо публикации первая сделка."""
    if src == "coinbase":
        return [(f"coinbase{tk}", tk, t0) for tk, t0 in vl.coinbase_coins(tries=2).items()]
    if src == "upbit":
        return [(f"upbit{x['id']}", x["title"],
                 pd.Timestamp(x["first_listed_at"]).tz_convert("UTC")) for x in u.feed(1)]
    cat = (df.get(BINANCE.format(page=1)).get("data") or {}).get("catalogs") or []
    return [(x["code"], x["title"], pd.Timestamp(int(x["releaseDate"]), unit="ms", tz="UTC"))
            for x in (cat[0].get("articles") or [] if cat else [])]


def tickers(src: str, title: str) -> list[str]:
    if src == "upbit":
        return [x for x in u.tickers(title) if x not in u.STABLE]
    return [title] if src == "coinbase" else sp.tickers(title, "binance")


def taken(known: list[dict], src: str, token: str, t0: pd.Timestamp) -> bool:
    """Монета уже была: на этой же бирже — когда угодно, на другой — ближе восьми дней."""
    return any(k["token"] == token and (
        k["src"] == src or (not k["why"] and abs(_ms(t0) - k["release"]) <= NEAR.value // 10**6))
        for k in known)


def add(src: str, rows: list, now: pd.Timestamp, known: list[dict]) -> None:
    """Дописать новые события, у которых вход ещё впереди. Монета без живого перпа тоже пишется —
    с причиной, чтобы не проверять её каждый час; сделки по ней нет."""
    perps: set[str] | None = None
    for code, title, t0 in rows:
        t_in = t0.ceil("min") + u.B.delay
        if t_in <= now:
            continue
        for tk in tickers(src, title):
            if taken(known, src, tk, t0):
                continue
            perps = perps if perps is not None else df.live_perps()
            sym, why = u.check_perp(tk, t0, perps)
            if src == "coinbase" and not why and vl.other_coin(tk, str(sym), tries=2):
                why = "тот же тикер у другой монеты"
            ev = dict(kind="listing", src=src, ann=code, token=tk, sym=None if why else sym,
                      why=why, release=_ms(t0), t_in=_ms(t_in), t_out=_ms(t_in + u.B.hold),
                      first_seen=now.isoformat())
            df.jl_add(EVENTS, ev)
            known.append(ev)
            print(f"{now:%Y-%m-%d %H:%M} листинг {NAMES[src]}: {tk} — "
                  + (why or f"шорт {t_in:%d.%m %H:%M} UTC"), flush=True)


def poll(now: pd.Timestamp | None = None) -> None:
    """Прочитать все ленты, не чаще раза в час. Сбой одной не мешает другим."""
    lock = open(df.froot() / ".listing.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    now = now if now is not None else pd.Timestamp.now(tz="UTC")
    p = df.froot() / "listing_state.json"
    st = json.loads(p.read_text()) if p.exists() else {}
    if st.get("tried") and now - pd.Timestamp(st["tried"]) < EVERY:
        return
    st["tried"] = now.isoformat()
    ok, known = st.setdefault("ok", {}), df.jl_read(EVENTS)
    for src, name in NAMES.items():
        ok.setdefault(src, now.isoformat())             # молчание считаем с первого запуска
        try:
            rows = read_feed(src)
            if not rows:                                # формат сменился или доступ закрыт
                raise RuntimeError("лента пустая")
            add(src, rows, now, known)
            ok[src] = now.isoformat()
        except Exception as e:                          # noqa: BLE001 — остальные ленты важнее
            print(f"{now:%Y-%m-%d %H:%M} лента листингов {name}: {type(e).__name__}: "
                  f"{str(e)[:120]}", flush=True)
    watch(st, now)
    p.write_text(json.dumps(st))


def watch(st: dict, now: pd.Timestamp) -> None:
    """Лента молчит дольше 12 часов — одно сообщение админам, ожила — ещё одно. До входа сутки,
    поэтому короткие сбои сделок не теряют и тревоги не стоят."""
    from scripts import delist_demo as demo

    silent = set(st.get("silent", []))
    for src, name in NAMES.items():
        hours = (now - pd.Timestamp(st["ok"][src])).total_seconds() / 3600
        dead = hours > SILENT.total_seconds() / 3600
        if dead == (src in silent):
            continue
        demo._load_env()
        if demo.send_telegram(
                f"⚠️ Лента листингов {name} не читается {hours:.0f} ч. Через сутки начнём "
                f"пропускать демо-шорты после листингов. Смотреть logs/delist_forward.log"
                if dead else f"✅ Лента листингов {name} снова читается."):
            silent ^= {src}
    st["silent"] = sorted(silent)


if __name__ == "__main__":
    poll()
