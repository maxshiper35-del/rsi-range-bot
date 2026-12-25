"""Сборщик листингов для демо №36-Д (scripts/listing_events.py). Сети в тестах нет."""
from __future__ import annotations

import json

import pandas as pd
import pytest

from scripts import delist_demo as demo
from scripts import delist_forward as df
from scripts import listing_events as le

NOW = pd.Timestamp("2027-01-15T10:00:00+00:00")
H = pd.Timedelta(hours=1)
KRW = "에픽체인(EPIC) 신규 거래지원 안내 (KRW, BTC, USDT 마켓)"


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    b = {"upbit": [("upbit1", "점검 안내", NOW)], "binance": [("c0", "Notice", NOW)], "asked": [],
         "coinbase": [("coinbaseOLD", "OLD", NOW - 900 * 24 * H)], "alien": set(),
         "perps": {"EPICUSDT", "NEWUSDT"}, "young": set(), "sent": [], "delivered": 1}

    def feed(src):
        if isinstance(b[src], Exception):
            raise b[src]
        return b[src]

    def check(tk, t0, perps):
        b["asked"].append(tk)
        sym = f"{tk}USDT"
        if sym not in perps:
            return None, "нет перпа Binance"
        return sym, "перп моложе 7 дней" if tk in b["young"] else ""

    monkeypatch.setattr(le, "read_feed", feed)
    monkeypatch.setattr(le.u, "check_perp", check)
    monkeypatch.setattr(le.vl, "other_coin", lambda tk, sym, tries: tk in b["alien"])
    monkeypatch.setattr(df, "live_perps", lambda: b["perps"])
    monkeypatch.setattr(demo, "_load_env", lambda: None)
    monkeypatch.setattr(demo, "send_telegram", lambda t: b["sent"].append(t) or b["delivered"])
    return b


def rows():
    return df.jl_read(le.EVENTS)


def test_new_listing_gets_entry_in_a_day_and_exit_in_a_week(box):
    t0 = NOW - 2 * H + pd.Timedelta(seconds=17)         # опубликовано в 08:00:17
    box["upbit"] = [("upbit7", KRW, t0)]
    le.poll(NOW)
    ev = rows()[0]
    t_in = pd.Timestamp("2027-01-16T08:01:00+00:00")    # от первой полной минуты, как в №36-В
    assert (ev["src"], ev["ann"], ev["token"], ev["sym"]) == ("upbit", "upbit7", "EPIC", "EPICUSDT")
    assert pd.Timestamp(ev["t_in"], unit="ms", tz="UTC") == t_in
    assert pd.Timestamp(ev["t_out"], unit="ms", tz="UTC") == t_in + pd.Timedelta(days=7)
    state: dict = {}
    assert demo.register(state, rows(), le._ms(NOW))    # событие понятно демо-скрипту
    assert state["upbit7:EPIC"]["state"] == "pending" and state["upbit7:EPIC"]["kind"] == "listing"


def test_feeds_are_read_once_an_hour(box):
    le.poll(NOW)
    box["upbit"] = [("upbit7", KRW, NOW)]
    le.poll(NOW + pd.Timedelta(minutes=5))
    assert rows() == []
    le.poll(NOW + H)
    le.poll(NOW + 2 * H)                                # второй раз то же объявление не пишем
    assert [e["token"] for e in rows()] == ["EPIC"] and box["asked"] == ["EPIC"]


def test_old_notice_and_missing_perp_make_no_trade(box):
    box["upbit"] = [("upbit6", KRW, NOW - 25 * H)]      # вход уже позади
    box["binance"] = [("c1", "Binance Will List Fresh (FRESH) with Seed Tag Applied", NOW - H),
                      ("c2", "Binance Will List New (NEW)", NOW - H)]
    box["young"] = {"NEW"}
    le.poll(NOW)
    le.poll(NOW + H)
    assert [(e["token"], e["sym"], bool(e["why"])) for e in rows()] == \
        [("FRESH", None, True), ("NEW", None, True)]
    assert box["asked"] == ["FRESH", "NEW"]             # отсеянных каждый час не перепроверяем
    state: dict = {}
    assert not demo.register(state, rows(), le._ms(NOW)) and state == {}


def test_second_exchange_within_eight_days_is_the_same_trade(box):
    box["upbit"] = [("upbit7", KRW, NOW)]
    le.poll(NOW)
    box["upbit"] = [("upbit8", "점검 안내", NOW)]
    title = "Binance Will List Epic Chain (EPIC)"
    box["binance"] = [("c5", title, NOW + pd.Timedelta(days=5))]
    le.poll(NOW + pd.Timedelta(days=5))
    assert len(rows()) == 1
    box["binance"] = [("c6", title, NOW + pd.Timedelta(days=9))]
    le.poll(NOW + pd.Timedelta(days=9))
    assert [e["ann"] for e in rows()] == ["upbit7", "c6"]
    box["binance"] = [("c7", "Introducing Epic Chain (EPIC) on Binance HODLer Airdrops!",
                       NOW + pd.Timedelta(days=40))]    # на той же бирже — только первое
    le.poll(NOW + pd.Timedelta(days=40))
    assert len(rows()) == 2


def test_first_coinbase_trade_is_a_listing(box):
    box["coinbase"] += [("coinbaseNEW", "NEW", NOW - H), ("coinbaseEPIC", "EPIC", NOW - H)]
    box["alien"] = {"EPIC"}                             # тикер совпал, а цена чужая
    le.poll(NOW)
    le.poll(NOW + H)
    assert [(e["src"], e["token"], e["why"]) for e in rows()] == \
        [("coinbase", "NEW", ""), ("coinbase", "EPIC", "тот же тикер у другой монеты")]
    state: dict = {}
    demo.register(state, rows(), le._ms(NOW))
    assert [demo.label(r) for r in state.values()] == ["NEW (листинг Coinbase)"]
    box["binance"] = [("c2", "Binance Will List New (NEW)", NOW + 48 * H)]
    le.poll(NOW + 48 * H)                               # через двое суток — та же сделка
    assert len(rows()) == 2


def test_coinbase_coins_grow_from_the_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    old = "2024-05-01T16:00:00Z"
    (le.vl.vroot() / "coinbase_first.json").write_text(json.dumps(
        {"AAA-USD": old, "RNDR-USD": old, "USDS-USD": old}))
    pairs = ["AAA-USD", "AAA-USDC", "RENDER-USD", "NEW-USDC", "NEW-USD", "WAIT-USD", "NEW-BTC"]
    monkeypatch.setattr(le.vl, "get", lambda url, tries: [
        {"id": p, "quote_currency": p.split("-")[1]} for p in pairs])
    asked: list[str] = []
    trades = {"AAA-USDC": "2027-01-15T07:00:00Z", "RENDER-USD": "2027-01-15T07:00:00Z",
              "NEW-USDC": "2027-01-15T08:00:00.5Z", "NEW-USD": "2027-01-15T09:00:00Z"}
    monkeypatch.setattr(le.vl, "coinbase_first",
                        lambda pid, tries: asked.append(pid) or trades.get(pid))
    got = {tk: t0 for _, tk, t0 in le.read_feed("coinbase")}
    assert got == {"AAA": pd.Timestamp(old), "RNDR": pd.Timestamp(old),
                   "NEW": pd.Timestamp("2027-01-15T08:00:00.5Z")}
    asked.clear()
    (le.vl.vroot() / "coinbase_first.json").unlink()    # дальше кэш исследований не нужен
    assert {tk for _, tk, _ in le.read_feed("coinbase")} == {"AAA", "RNDR", "NEW"}
    assert asked == ["WAIT-USD"]                        # сделок не было — спросим ещё раз


def test_same_ticker_other_coin_is_told_by_price(monkeypatch):
    price = {"/PEPE-USD/": "0.00001", "PEPEUSDT": "0.0102",
             "/META-USDC/": "7.1", "METAUSDT": "1200"}

    def get(url, *_):
        return next(({"price": v} for k, v in price.items() if k in url), None)

    monkeypatch.setattr(le.vl, "get", get)
    monkeypatch.setattr(df, "get", get)
    assert not le.vl.other_coin("PEPE", "1000PEPEUSDT")
    assert le.vl.other_coin("META", "METAUSDT")
    assert le.vl.per_coin("BABYDOGE", "1MBABYDOGEUSDT") == le.vl.per_coin("X", "1000000XUSDT")


def test_broken_feed_does_not_stop_the_other(box, capsys):
    box["upbit"] = OSError("429")
    box["binance"] = [("c2", "Binance Will List New (NEW)", NOW)]
    le.poll(NOW)
    assert [e["token"] for e in rows()] == ["NEW"]
    assert "лента листингов Upbit: OSError: 429" in capsys.readouterr().out
    assert box["sent"] == []                            # первый сбой — ещё не тревога


def test_silent_feed_is_reported_once(box):
    le.poll(NOW)
    box["upbit"] = []                                   # пустая лента — тоже сбой
    le.poll(NOW + 12 * H)
    assert box["sent"] == []
    box["delivered"] = 0                                # Telegram недоступен: скажем позже
    le.poll(NOW + 13 * H)
    box["delivered"] = 1
    le.poll(NOW + 14 * H)
    le.poll(NOW + 15 * H)
    assert len(box["sent"]) == 2 and "Upbit не читается 14 ч" in box["sent"][1]
    box["upbit"] = [("upbit1", "점검 안내", NOW)]
    le.poll(NOW + 16 * H)
    assert len(box["sent"]) == 3 and "снова читается" in box["sent"][2]
    assert json.loads((df.froot() / "listing_state.json").read_text())["silent"] == []


def test_feed_rows_are_parsed(monkeypatch):
    monkeypatch.setattr(le.u, "feed", lambda page: [
        {"id": 7001, "title": KRW, "first_listed_at": "2027-01-15T18:00:02+09:00"}])
    assert le.read_feed("upbit") == [("upbit7001", KRW, pd.Timestamp("2027-01-15T09:00:02+00:00"))]
    asked = []
    monkeypatch.setattr(df, "get", lambda url: asked.append(url) or {"data": {"catalogs": [
        {"articles": [{"code": "c", "title": "T", "releaseDate": 1_800_000_000_000}]}]}})
    t0 = pd.Timestamp(1_800_000_000_000, unit="ms", tz="UTC")
    assert le.read_feed("binance") == [("c", "T", t0)]
    assert "catalogId=48&" in asked[0]
    monkeypatch.setattr(df, "get", lambda url: {"data": {"catalogs": []}})
    assert le.read_feed("binance") == []


def test_collector_reads_listings_even_after_its_own_failure(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    calls = []
    monkeypatch.setattr(df, "cmd_poll", lambda a: calls.append("делистинги"))
    monkeypatch.setattr(le, "poll", lambda: calls.append("листинги"))
    df.cmd_poll_all(None)
    assert calls == ["делистинги", "листинги"]

    def empty(a):
        raise SystemExit(1)                             # пустая лента №30: опрос не засчитан

    monkeypatch.setattr(df, "cmd_poll", empty)
    with pytest.raises(SystemExit):
        df.cmd_poll_all(None)
    assert calls == ["делистинги", "листинги", "листинги"]

    def boom():
        raise ValueError("битый файл")

    monkeypatch.setattr(df, "cmd_poll", lambda a: None)
    monkeypatch.setattr(le, "poll", boom)
    df.cmd_poll_all(None)                               # сбой листингов сборщик №30 не роняет
    assert "листинги: ValueError" in capsys.readouterr().out
