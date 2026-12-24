"""События Binance (25.12.2026): разбор ленты, свежесть, один раз в канал и каждому в личку."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.brain import exchange_events as ee

NOW = datetime(2026, 12, 8, 3, 10, tzinfo=timezone.utc)
START = NOW - timedelta(hours=2)                                 # бот первый раз прочитал ленту
DELIST = "Binance Will Delist GLMR, GNS, HEI, MOVR on 2026-12-22"
TAG = ("Binance Will Extend the Monitoring Tag to Include BANK, INIT & ZIL, "
       "Remove the Seed Tag for MORPHO & HYPE on 2026-12-08")
BODY = {"node": "root", "child": [
    {"node": "element", "tag": "p", "child": [
        {"node": "text", "text": "Deposits will not be credited after "},
        {"node": "text", "text": "2026-12-23 03:00 (UTC)"}, {"node": "text", "text": "."}]},
    {"node": "element", "tag": "li", "child": [
        {"node": "text", "text": "Binance Futures will close all positions and conduct an "
         "automatic settlement on the contracts of the aforementioned token(s) at&nbsp;"},
        {"node": "text", "text": "2026-12-14 09:00 (UTC)."}]},
    {"node": "element", "tag": "p", "child": [
        {"node": "element", "tag": "a", "child": [{"node": "text", "text": "Withdrawals"}]},
        {"node": "text", "text": "\xa0of these token(s) from Binance will not be supported after "},
        {"node": "element", "tag": "strong", "child": [
            {"node": "text", "text": "2027-02-21 03:00 (UTC)"}]}]}]}


def _feed(delist: list, tag: list, body=BODY):
    """Подмена сети: списки (код, заголовок, время) по разделам и текст статьи."""
    def get(url: str) -> dict:
        if "detail" in url:
            return {"data": {"body": json.dumps(body)}}
        arts = delist if "catalogId=161" in url else tag
        return {"data": {"catalogs": [{"articles": [
            {"code": c, "title": t, "releaseDate": int(at.timestamp() * 1000)}
            for c, t, at in arts]}]}}
    return get


_OLD = [("old", "Notice of Removal of Spot Trading Pairs - 2026-11-20", NOW - timedelta(days=18))]


@pytest.mark.parametrize("title, want", [
    (DELIST, ("delist", ("GLMR", "GNS", "HEI", "MOVR"), "2026-12-22")),
    ("Binance Will Delist GRS, NAS and GO on 2022-07-08", ("delist", ("GRS", "NAS", "GO"),
                                                           "2022-07-08")),
    (TAG, ("tag", ("BANK", "INIT", "ZIL"), None)),
    ("Binance Will Extend the Monitoring Tag to GPS on 2025-03-07", ("tag", ("GPS",), None)),
    ("Binance Will Delist 币安人生 and ABC on 2027-01-08", ("delist", ("币安人生", "ABC"),
                                                          "2027-01-08")),
    ("Binance Will Delist USDP on 2026-09-24", None),                    # стейблкоин
    ("Binance Will Delist Non-MiCA Compliant Stablecoin Trading Pairs For EEA Users on "
     "2025-03-31", None),
    ("Binance Margin Will Delist INIT on 2026-12-22", None),             # монета остаётся на бирже
    ("Binance Futures Will Delist USDⓈ-M FLEXUSDT TradFi Perpetual Contract (2026-12-29)", None),
    ("Notice of Removal of Spot Trading Pairs - 2026-12-18", None),
    ("Binance Will Remove the Monitoring Tag for ZEC and the Seed Tag for ENA on 2025-07-09", None),
])
def test_parse_title(title, want):
    got = ee.parse_title(title)
    assert (got and (got["kind"], got["coins"], got["delist_on"])) == want


def test_article_dates():
    """Фьючерсы закрывают раньше спота; срок ввода — не срок вывода; дат несколько — ранняя."""
    assert ee.parse_dates(ee._article_text(BODY)) == {"futures_until": "2026-12-14 09:00",
                                                      "withdraw_until": "2027-02-21"}
    none = {"futures_until": None, "withdraw_until": None}
    assert ee.parse_dates("Deposits will not be supported after 2026-12-23 03:00 (UTC).") == none
    two = ("Withdrawals of A will not be supported after 2027-02-21. "
           "Withdrawals of B will not be supported after 2027-01-10.")
    assert ee.parse_dates(two)["withdraw_until"] == "2027-01-10"


def test_first_run_only_remembers_then_new_article_is_announced(fresh_db):
    """Включение оповещений не рассылает то, что уже висело в ленте."""
    tag_old = [("t1", TAG, NOW - timedelta(hours=20))]
    assert ee.sync(START, _feed([("d0", DELIST, NOW - timedelta(hours=3))], tag_old)) == []
    assert ee.pending() == []
    new = [("d1", "Binance Will Delist PNUT on 2026-12-16", NOW)]
    assert len(ee.sync(NOW, _feed(new, tag_old))) == 1
    assert ee.sync(NOW, _feed(new, tag_old)) == []               # та же статья — не вторая новость
    (ev,) = ee.pending()
    assert ev["coins"] == "PNUT" and ev["withdraw_until"] == "2027-02-21"
    assert ev["futures_until"] == "2026-12-14 09:00"


def test_late_discovery_after_outage(fresh_db):
    """Mac был выключен: дата снятия прошла или метке больше двух суток — молчим, а делистинг
    с датой впереди ещё полезен."""
    ee.sync(START, _feed(_OLD, _OLD))
    got = ee.sync(NOW + timedelta(hours=60), _feed(
        [("a", DELIST, NOW), ("b", "Binance Will Delist PNUT on 2026-12-10", NOW)],
        [("c", TAG, NOW)]))
    assert [r["code"] for r in ee.pending()] == ["a"] and len(got) == 1
    rows = fresh_db.query("SELECT code, state FROM exchange_events")
    states = {r["code"]: r["state"] for r in rows}
    assert states == {"a": "new", "b": "old", "c": "old"}
    late = [("d", "Binance Will Delist ONE on 2026-12-30", NOW)]
    assert ee.sync(NOW + timedelta(hours=80), _feed(late, _OLD)) == []       # трое суток прошли


def test_empty_feed_is_a_failure_and_writes_nothing(fresh_db):
    """Пустая лента — сменился формат или закрыт доступ, а не «новостей нет»."""
    from app import runtime
    with pytest.raises(RuntimeError):
        ee.sync(NOW, _feed([("d0", DELIST, NOW)], []))
    assert fresh_db.query("SELECT * FROM exchange_events") == []
    assert runtime.exchange_events_since() is None               # первым запуском не считается


def test_feed_without_events_at_start_does_not_swallow_the_next_one(fresh_db):
    """Отметка первого запуска — отдельно от таблицы: в ленте могло не быть ни одного события."""
    assert ee.sync(START, _feed(_OLD, _OLD)) == []
    assert fresh_db.query("SELECT * FROM exchange_events") == []
    assert len(ee.sync(NOW, _feed([("a", DELIST, NOW)], _OLD))) == 1


def test_missing_dates_do_not_block_news(fresh_db):
    ee.sync(START, _feed(_OLD, _OLD))
    ee.sync(NOW, _feed([("a", DELIST, NOW)], _OLD, body=None))
    (ev,) = ee.pending()
    assert ev["withdraw_until"] is None and ev["futures_until"] is None


# --- текст -----------------------------------------------------------------------------------
def _ev(**kw) -> dict:
    return {"id": 1, "kind": "delist", "code": "abc", "coins": "GLMR,GNS,HEI,MOVR",
            "released_at": "2026-12-08T03:00:11+00:00", "delist_on": "2026-12-22",
            "futures_until": "2026-12-14 09:00", "withdraw_until": "2027-02-21",
            "seen_at": NOW.isoformat(), "channel": None, **kw}


def test_delist_text_has_dates_facts_and_no_trade_call():
    from app.delivery import templates
    txt = templates.render_exchange_event(_ev(), [
        {"symbol": "MOVR/USDT:USDT", "side": "LONG"}, {"symbol": "BTC/USDT:USDT", "side": "SHORT"}])
    assert "Binance убирает GLMR, GNS, HEI и MOVR" in txt
    assert "Объявлено 08.12.2026 в 03:00 UTC. Если эти монеты у вас" in txt
    assert (txt.index("фьючерсы биржа закроет сама <b>14.12.2026</b> в 09:00 UTC")
            < txt.index("на споте можно до <b>22.12.2026</b>")
            < txt.index("вывести с биржи — до <b>21.02.2027</b>"))
    f = ee.FACTS
    assert f"{f['lower_n']} из {f['delist_n']}" in txt and f"{f['spike_n']} из" in txt
    assert "открыт сигнал по такой монете: MOVR LONG" in txt and "BTC" not in txt
    assert "не сигнал и не совет" in txt and "announcement/detail/abc" in txt
    assert "шорт" not in txt.lower()                             # к сделке не зовём
    one = templates.render_exchange_event(_ev(coins="PNUT", withdraw_until=None,
                                              futures_until=None))
    assert "Если эта монета у вас" in one and "срок вывода — в объявлении" in one
    assert "фьючерсы биржа" not in one


def test_tag_text_and_multiplier_symbols():
    from app.delivery import templates
    txt = templates.render_exchange_event(
        _ev(kind="tag", coins="PEPE", delist_on=None),
        [{"symbol": "1000PEPE/USDT:USDT", "side": "SHORT"}])
    assert "Метка риска на Binance: PEPE" in txt and f"({ee.FACTS['tag_delisted_pct']}%)" in txt
    assert "Торги идут как раньше" in txt and "PEPE SHORT" in txt


# --- рассылка --------------------------------------------------------------------------------
class _Tg:
    """Telegram-заглушка: кому что ушло и какие ошибки отдавать."""

    def __init__(self, channel_err=None, dm_err=None):
        self.posts: list[str] = []
        self.dms: list[int] = []
        self.channel_err, self.dm_err = channel_err, dm_err or {}

    async def post(self, text: str) -> int:
        if self.channel_err:
            raise self.channel_err
        self.posts.append(text)
        return 777

    async def dm(self, uid: int, text: str) -> None:
        if uid in self.dm_err:
            raise self.dm_err[uid]
        self.dms.append(uid)


def _deliver(tg, users, now=NOW, channel=True):
    from app.delivery import event_alerts
    return asyncio.run(event_alerts.deliver_pending(
        now, [], users, post_channel=tg.post if channel else None, send_dm=tg.dm,
        is_dead=lambda e: "blocked" in str(e), pause_s=0))


@pytest.fixture
def one_event(fresh_db):
    from app.delivery import payments
    ee.sync(START, _feed(_OLD, _OLD))
    ee.sync(NOW, _feed([("a", DELIST, NOW)], _OLD))
    for uid in (1, 2, 3):
        payments.register_user(uid)
    return fresh_db


def _row(db):
    return db.query_one("SELECT * FROM exchange_events WHERE code='a'")


def test_channel_and_each_user_exactly_once(one_event):
    tg = _Tg()
    assert _deliver(tg, [1, 2, 3]) == 3
    assert len(tg.posts) == 1 and tg.dms == [1, 2, 3]
    assert _row(one_event)["state"] == "done" and _row(one_event)["channel_msg_id"] == 777
    _deliver(tg, [1, 2, 3])
    assert len(tg.posts) == 1 and tg.dms == [1, 2, 3]


def test_mute_skips_and_quiet_hours_wait(one_event):
    from app.delivery import payments
    payments.set_muted(1, True)
    payments.set_quiet_hours(2, 0, 6)                            # сейчас 03 UTC — тихо
    tg = _Tg()
    _deliver(tg, [1, 2, 3])
    assert tg.dms == [3] and _row(one_event)["state"] == "new"
    _deliver(tg, [1, 2, 3], NOW + timedelta(hours=4))            # 07 UTC — тишина кончилась
    assert tg.dms == [3, 2] and len(tg.posts) == 1 and _row(one_event)["state"] == "done"


def test_quiet_hours_do_not_outlive_the_news(one_event):
    from app.delivery import payments
    payments.set_quiet_hours(2, 0, 6)
    tg = _Tg()
    _deliver(tg, [2])
    _deliver(tg, [2], NOW + timedelta(hours=25))
    assert tg.dms == [] and _row(one_event)["state"] == "done"


def test_timeout_is_not_retried_but_no_connection_is(one_event):
    """Таймаут мог прийти после доставки — второй раз не шлём; нет соединения — повторяем."""
    offline = OSError("Cannot connect to host api.telegram.org:443")
    tg = _Tg(channel_err=offline)
    _deliver(tg, [1])
    assert _row(one_event)["channel"] is None and tg.dms == []   # всё повторится целиком
    tg = _Tg(dm_err={1: TimeoutError("Request timeout error"), 2: offline})
    _deliver(tg, [1, 2, 3])
    assert len(tg.posts) == 1 and tg.dms == []                   # на человеке 2 связь пропала
    tg.dm_err = {}
    _deliver(tg, [1, 2, 3])
    assert tg.dms == [2, 3] and len(tg.posts) == 1               # 1 — таймаут, повторно не шлём


def test_day_without_telegram_closes_the_event(one_event):
    """Сутки без связи — уже не новость: ни в канал, ни в личку."""
    tg = _Tg()
    _deliver(tg, [1], NOW + timedelta(hours=25))
    assert tg.posts == [] and tg.dms == [] and _row(one_event)["state"] == "done"


def test_interrupted_channel_post_is_not_repeated(one_event, caplog):
    ee.set_channel(_row(one_event)["id"], "sending")             # рестарт посреди отправки
    tg = _Tg()
    _deliver(tg, [1])
    assert tg.posts == [] and tg.dms == [1] and _row(one_event)["channel"] == "failed"
    assert any(r.levelname == "ERROR" for r in caplog.records)


def test_channel_off_and_blocked_user(one_event):
    tg = _Tg(dm_err={2: RuntimeError("Forbidden: bot was blocked by the user")})
    _deliver(tg, [1, 2], channel=False)
    assert tg.posts == [] and tg.dms == [1] and _row(one_event)["channel"] == "off"
    assert one_event.query_one("SELECT is_active FROM users WHERE tg_id=2")["is_active"] == 0


def test_feed_poll_alerts_once_an_hour_of_silence():
    from app.delivery import event_alerts
    t = [0.0]
    poll = event_alerts.FeedPoll(lambda: t[0])
    assert poll.due() and not poll.due()
    t[0] = ee.POLL_EVERY_S
    assert poll.due()
    for _ in range(event_alerts.FAILS_TO_ALERT - 1):
        poll.failed(OSError("429"))
    with pytest.raises(RuntimeError, match="12 раз подряд"):
        poll.failed(OSError("429"))


def test_flag_default_on_and_in_admin_settings(fresh_db):
    from app import runtime, webapp
    assert runtime.exchange_events_enabled() is True
    runtime.set_value("exchange_events_enabled", "0")
    assert runtime.effective()["exchange_events_enabled"] is False
    assert "exchange_events_enabled" in webapp._ADMIN_SETTINGS
