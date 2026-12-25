"""Демо-шорты после делистингов (№30-Д) и листингов (№36-Д): scripts/delist_demo.py и
app/v2/demo_ledger.py.

Биржа — подделка в памяти, часы — подменные: тесты не ходят в сеть и не ждут."""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone

import pytest

from app.v2 import demo_ledger as L
from scripts import delist_demo as dd

H = 3_600_000
T_REL = 1_800_000_000_000 // H * H + 30 * 60_000        # публикация в ХХ:30
T_IN = dd.t_in_ms(T_REL)
DELIST = datetime.fromtimestamp((T_IN + 3 * 24 * H) / 1000, timezone.utc).strftime("%Y-%m-%d")
T_OUT = dd.t_out_ms(DELIST)
SYM = "EPIC/USDT:USDT"
REAL_AGE = dd.collector_age_ms                          # до подмены в фикстуре


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class FakeEx:
    """Минимум ccxt.bingx, которым пользуется скрипт: hedge-счёт с одной монетой."""

    def __init__(self, price=2.0, symbols=(SYM,)):
        self.markets = {s: {"active": True, "swap": True,
                            "limits": {"amount": {"min": 1.0}, "cost": {"min": 2.0}}}
                        for s in symbols}
        self.price = price
        self.pos: dict = {}
        self.orders: dict = {}
        self.sent: list = []
        self.cancelled: list = []
        self.trades: list = []
        self.fail_stop = False
        self.n = 0
        self.raw_fills: list = []
        self.raw_calls: list = []
        self.raw_fail = False
        self.lev = {"LONG": 20, "SHORT": 20}            # как по умолчанию на демо-счёте BingX
        self.lev_sets: list = []                        # (сторона, плечо, сколько ордеров уже ушло)
        self.lev_mode = "ok"                            # ok / ignore / refuse / blind
        self.income: list = []
        self.income_fail = False

    def market(self, s):
        return self.markets[s]

    def fetch_ticker(self, s):
        return {"last": self.price}

    def amount_to_precision(self, s, a):
        return str(math.floor(a))

    def price_to_precision(self, s, p):
        return f"{p:.4f}"

    def fetch_positions(self, symbols=None):
        return [{"symbol": s, "side": side.lower(), "contracts": q, "entryPrice": self.price}
                for (s, side), q in self.pos.items() if q > 0]

    def create_order(self, symbol, typ, side, qty, price, params=None):
        params = dict(params or {})
        self.n += 1
        oid = f"o{self.n}"
        self.sent.append({"id": oid, "symbol": symbol, "type": typ, "side": side, "qty": qty,
                          "params": params})
        if "stopLossPrice" in params:
            if self.fail_stop:
                raise RuntimeError("101400 SL price rejected")
            o = {"id": oid, "status": "open", "average": None, "amount": qty,
                 "stop": params["stopLossPrice"]}
        elif side == "sell":
            self.pos[(symbol, "SHORT")] = self.pos.get((symbol, "SHORT"), 0.0) + qty
            o = {"id": oid, "status": "closed", "average": self.price, "fee": {"cost": 0.075},
                 "timestamp": dd.now_ms()}
        else:
            self.pos[(symbol, "SHORT")] -= qty
            o = {"id": oid, "status": "closed", "average": self.price, "fee": {"cost": 0.075},
                 "timestamp": dd.now_ms()}
        self.orders[oid] = o
        return dict(o)

    def fetch_order(self, oid, symbol):
        return dict(self.orders[oid])

    def cancel_order(self, oid, symbol):
        self.cancelled.append(oid)
        self.orders[oid]["status"] = "canceled"

    def fetch_my_trades(self, symbol, since=None, limit=None):
        return list(self.trades)

    def fetch_funding_history(self, symbol, since=None, limit=None):
        return []

    def swapV2PrivateGetTradeAllFillOrders(self, params):       # noqa: N802 — имя как в ccxt
        self.raw_calls.append(params)
        if self.raw_fail:
            raise TimeoutError("сеть")
        return {"code": 0, "data": {"fill_orders": list(self.raw_fills)}}

    def fetch_leverage(self, symbol):
        if self.lev_mode == "blind" and self.lev_sets:
            raise TimeoutError("сеть")                  # смена прошла, перечитать не вышло
        return {"longLeverage": self.lev["LONG"], "shortLeverage": self.lev["SHORT"]}

    def set_leverage(self, x, symbol, params=None):
        if self.lev_mode == "refuse":
            raise RuntimeError("80014 leverage rejected")
        self.lev_sets.append((params["side"], x, len(self.sent)))
        if self.lev_mode != "ignore":
            self.lev[params["side"]] = x

    def swapV2PrivateGetUserIncome(self, params):               # noqa: N802 — имя как в ccxt
        assert params["incomeType"] == "INSURANCE_CLEAR" and params["symbol"] == "EPIC-USDT"
        if self.income_fail:
            raise TimeoutError("сеть")
        return {"code": 0, "data": list(self.income)}

    def liquidate(self, px):
        """Биржа ликвидировала шорт: позиции нет, стоп снят, в доходе — INSURANCE_CLEAR."""
        for o in self.orders.values():
            if o["status"] == "open":
                o["status"] = "canceled"
        self.pos[(SYM, "SHORT")] = 0.0
        self.trades.append({"side": "buy", "price": px, "timestamp": dd.now_ms(),
                            "fee": {"cost": 0.08}, "info": {"positionSide": "SHORT"}})
        self.income = [{"incomeType": "INSURANCE_CLEAR", "info": "Liquidation", "income": "-7.41"}]

    def delist(self, symbol, fills):
        """BingX снял перп: рынка в списке больше нет, позицию биржа закрыла сама."""
        del self.markets[symbol]
        self.pos[(symbol, "SHORT")] = 0.0
        self.raw_fills = fills

    def trigger_stop(self, oid, px):
        """Стоп сработал как на BingX: ордер closed без цены, исполнение — отдельной сделкой."""
        o = self.orders[oid]
        o["status"] = "closed"
        self.pos[(SYM, "SHORT")] -= o["amount"]
        self.trades.append({"side": "buy", "price": px, "timestamp": dd.now_ms(),
                            "fee": {"cost": 0.1}, "info": {"positionSide": "SHORT"}})


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    clock = Clock(T_REL + 10 * 60_000)
    monkeypatch.setattr(dd, "now_ms", clock)
    clock.sent = []                                     # что ушло бы в Telegram
    dd._OUTBOX.clear()
    monkeypatch.setattr(dd, "send_telegram", lambda text: clock.sent.append(text) or 1)
    clock.collector_age = 0                             # сборщик жив, если тест не скажет иначе
    monkeypatch.setattr(dd, "collector_age_ms", lambda: clock.collector_age)

    def sleep(sec):
        clock.t += max(1, int(sec * 1000))

    return clock, sleep


def add_event(token="EPIC", sym="EPICUSDT", release=T_REL, delist=DELIST, ann="abc-123-def-456"):
    L.root().mkdir(parents=True, exist_ok=True)
    with open(L.root() / "events.jsonl", "a") as f:
        f.write(json.dumps({"ann": ann, "token": token, "sym": sym, "release": release,
                            "first_seen": "2027-01-15T08:35:00+00:00", "delist": delist}) + "\n")


def run(ex, sleep):
    made = []

    def factory():
        made.append(1)
        return ex

    state = dd.tick(ex_factory=factory, sleep=sleep)
    return state, len(made)


def only(state):
    return next(iter(state.values()))


def test_entry_time_matches_paper_rule():
    # публикация 08:30 → первый час не раньше 09:30 → 10:00; ровно 09:00 → 10:00
    base = 1_800_000_000_000 // H * H
    assert dd.t_in_ms(base + 30 * 60_000) == base + 2 * H
    assert dd.t_in_ms(base) == base + H
    assert dd.t_in_ms(base + 1) == base + 2 * H


def test_waits_without_touching_exchange(env):
    _clock, sleep = env
    add_event()
    state, made = run(FakeEx(), sleep)
    assert only(state)["state"] == "pending" and made == 0


def test_enters_short_with_own_stop(env):
    clock, sleep = env
    add_event()
    clock.t = T_IN - 30_000                             # за 30 секунд до входа: тик ждёт
    ex = FakeEx(price=2.0)
    row = only(run(ex, sleep)[0])
    assert clock.t >= T_IN and clock.t < T_IN + 2_000   # вошли в начале часа
    entry, stop = ex.sent
    assert (entry["side"], entry["qty"]) == ("sell", 75.0)          # 150 VST / 2.0
    assert entry["params"]["positionSide"] == "SHORT"
    assert entry["params"]["clientOrderID"].startswith("rsiD")
    assert stop["side"] == "buy" and stop["params"]["stopLossPrice"] == pytest.approx(2.6)
    assert stop["params"]["hedged"] is True and stop["params"]["reduceOnly"] is True
    assert row["state"] == "open" and row["stop_id"] == stop["id"] and row["entry_px"] == 2.0
    assert L.open_positions() == [{"symbol": SYM, "side": "SHORT", "qty": 75.0}]


def test_late_event_is_skipped(env):
    clock, sleep = env
    clock.t = T_IN + dd.GRACE_MS + 1_000                # сборщик не работал: увидели поздно
    add_event()
    ex = FakeEx()
    state, made = run(ex, sleep)
    assert only(state)["state"] == "skipped" and made == 0 and not ex.sent


def test_no_binance_perp_is_not_an_event(env):
    _clock, sleep = env
    add_event(sym=None)
    assert only(run(FakeEx(), sleep)[0])["state"] == "skipped"


def test_skips_when_bingx_has_no_perp(env):
    clock, sleep = env
    add_event(token="QUICK", sym="QUICKUSDT")
    clock.t = T_IN
    ex = FakeEx()
    row = only(run(ex, sleep)[0])
    assert row["state"] == "skipped" and "BingX" in row["note"] and not ex.sent


def test_skips_when_bot_already_short(env):
    clock, sleep = env
    add_event()
    clock.t = T_IN
    ex = FakeEx()
    ex.pos[(SYM, "SHORT")] = 40.0                       # сделка executor по той же монете
    row = only(run(ex, sleep)[0])
    assert row["state"] == "skipped" and not ex.sent and ex.pos[(SYM, "SHORT")] == 40.0


def test_stop_rejected_closes_position(env):
    clock, sleep = env
    add_event()
    clock.t = T_IN
    ex = FakeEx()
    ex.fail_stop = True
    row = only(run(ex, sleep)[0])
    assert row["state"] == "error" and "стоп не встал" in row["note"]
    assert ex.pos[(SYM, "SHORT")] == 0.0                # без стопа позицию не держим
    assert L.open_positions() == []


def test_demo_off_blocks_new_entries(env):
    clock, sleep = env
    add_event()
    (L.root() / "DEMO_OFF").write_text("")
    clock.t = T_IN + 1_000
    ex = FakeEx()
    state, made = run(ex, sleep)
    assert only(state)["state"] == "skipped" and made == 0 and not ex.sent


def test_time_exit_cancels_only_own_stop(env):
    clock, sleep = env
    add_event()
    clock.t = T_IN
    ex = FakeEx(price=2.0)
    run(ex, sleep)
    foreign = ex.create_order(SYM, "market", "buy", 5.0, None,
                              params={"stopLossPrice": 9.9})["id"]     # чужой стоп
    ex.price = 1.5
    clock.t = T_OUT - 20_000
    row = only(run(ex, sleep)[0])
    assert clock.t >= T_OUT
    assert ex.cancelled == [row["stop_id"]] and ex.orders[foreign]["status"] == "open"
    assert ex.sent[-1]["side"] == "buy" and ex.sent[-1]["qty"] == 75.0
    assert row["state"] == "closed" and row["how"] == "время"
    assert row["gross"] == pytest.approx(0.25)
    assert row["net"] == pytest.approx(0.25 - 0.15 / 150.0)            # минус две комиссии
    assert L.open_positions() == []


def test_stop_hit_is_recorded_from_trades(env):
    clock, sleep = env
    add_event()
    clock.t = T_IN
    ex = FakeEx(price=2.0)
    stop_id = only(run(ex, sleep)[0])["stop_id"]
    clock.t = T_IN + 6 * 60_000
    ex.trigger_stop(stop_id, 2.63)                      # исполнение хуже уровня стопа
    sent_before = len(ex.sent)
    row = only(run(ex, sleep)[0])
    assert row["state"] == "closed" and row["how"] == "стоп" and row["exit_px"] == 2.63
    assert row["gross"] == pytest.approx(-0.315)
    assert len(ex.sent) == sent_before and not ex.cancelled          # ничего не слали и не снимали


def test_open_position_is_checked_every_five_minutes(env):
    clock, sleep = env
    add_event()
    clock.t = T_IN
    ex = FakeEx()
    run(ex, sleep)
    clock.t = T_IN + 60_000
    assert run(ex, sleep)[1] == 0                       # через минуту биржу не трогаем
    clock.t = T_IN + dd.CHECK_MS + 1_000
    assert run(ex, sleep)[1] == 1


def test_stop_cancelled_outside_is_restored(env):
    clock, sleep = env
    add_event()
    clock.t = T_IN
    ex = FakeEx()
    first = only(run(ex, sleep)[0])["stop_id"]
    ex.orders[first]["status"] = "canceled"             # сняли вне скрипта
    clock.t = T_IN + dd.CHECK_MS + 1_000
    row = only(run(ex, sleep)[0])
    assert row["state"] == "open" and row["stop_id"] != first
    assert ex.orders[row["stop_id"]]["status"] == "open"


def test_interrupted_entry_gets_its_stop(env):
    clock, sleep = env
    add_event()
    clock.t = T_IN
    ex = FakeEx()
    run(ex, sleep)
    state = L.load()
    row = only(state)
    row.update(state="entering", stop_id=None)          # тик оборвался сразу после входа
    L.save(state)
    ex.sent.clear()
    clock.t = T_IN + 60_000
    row = only(run(ex, sleep)[0])
    assert row["state"] == "open" and len(ex.sent) == 1 and "stopLossPrice" in ex.sent[0]["params"]


def test_step_failure_keeps_position_for_retry(env):
    clock, sleep = env
    add_event()
    clock.t = T_IN
    ex = FakeEx()
    run(ex, sleep)
    clock.t = T_OUT

    def boom(*a, **k):
        raise TimeoutError("сеть")

    real, ex.fetch_positions = ex.fetch_positions, boom
    row = only(run(ex, sleep)[0])
    assert row["state"] == "open" and "TimeoutError" in row["last_error"]
    ex.fetch_positions = real
    clock.t = T_OUT + 60_000
    assert only(run(ex, sleep)[0])["state"] == "closed"


def test_sandbox_guard():
    class Ex:
        urls = {"api": {"swap": "https://open-api-vst.{hostname}/openApi"}}

    dd.assert_sandbox(Ex())
    Ex.urls = {"api": {"swap": "https://open-api.{hostname}/openApi"}}
    with pytest.raises(RuntimeError):
        dd.assert_sandbox(Ex())
    Ex.urls = {"api": {"swap": "https://open-api-vst.{hostname}/openApi",
                       "spot": "https://open-api.{hostname}/openApi"}}
    with pytest.raises(RuntimeError):
        dd.assert_sandbox(Ex())


def test_ledger_survives_broken_file(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    assert L.open_positions() == []
    L.root().mkdir(parents=True)
    L.state_path().write_text("{не json")
    assert L.open_positions() == []
    L.state_path().write_text(json.dumps(["не", "словарь"]))
    assert L.open_positions() == []


def test_executor_does_not_call_demo_short_an_orphan(fresh_db, tmp_path, monkeypatch):
    from app.v2 import bingx_executor as bx

    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    ex = FakeEx()
    ex.pos[(SYM, "SHORT")] = 75.0
    assert len(bx.orphan_positions(ex)) == 1            # без учёта замера — сирота
    L.save({"a:EPIC": {"state": "open", "symbol": SYM, "qty": 75.0}})
    assert bx.orphan_positions(ex) == []
    L.save({"a:EPIC": {"state": "closed", "symbol": SYM, "qty": 75.0}})
    assert len(bx.orphan_positions(ex)) == 1            # закрытая сделка позицию не прикрывает


def test_selftest_round_trip_cleans_up(env):
    _clock, _sleep = env
    L.root().mkdir(parents=True, exist_ok=True)
    ex = FakeEx(price=0.1, symbols=("DOGE/USDT:USDT",))
    out = dd.selftest(ex, "DOGE/USDT:USDT")
    assert [o["side"] for o in ex.sent] == ["sell", "buy", "buy"]       # вход, стоп, закрытие
    assert ex.sent[0]["qty"] == 100.0 and ex.cancelled == [ex.sent[1]["id"]]
    assert out["статус стопа"] == "open" and out["стоп после снятия"] == "canceled"
    assert out["осталось шорта"] == 0.0 and "selftest" not in L.load()


def test_selftest_closes_position_even_if_stop_fails(env):
    L.root().mkdir(parents=True, exist_ok=True)
    ex = FakeEx(price=0.1, symbols=("DOGE/USDT:USDT",))
    ex.fail_stop = True
    with pytest.raises(RuntimeError):
        dd.selftest(ex, "DOGE/USDT:USDT")
    assert ex.pos[("DOGE/USDT:USDT", "SHORT")] == 0.0 and "selftest" not in L.load()


def test_selftest_refuses_when_bot_is_short(env):
    L.root().mkdir(parents=True, exist_ok=True)
    ex = FakeEx(price=0.1, symbols=("DOGE/USDT:USDT",))
    ex.pos[("DOGE/USDT:USDT", "SHORT")] = 50.0
    with pytest.raises(SystemExit):
        dd.selftest(ex, "DOGE/USDT:USDT")
    assert not ex.sent


def test_tick_ignores_selftest_row(env):
    _clock, sleep = env
    L.save({"selftest": {"selftest": True, "state": "entering", "symbol": SYM, "qty": 1.0,
                         "t_in": T_IN, "t_out": T_OUT, "token": "SELFTEST"}})
    state, made = run(FakeEx(), sleep)
    assert made == 0 and state["selftest"]["state"] == "entering"


def test_notifies_each_step_once(env):
    clock, sleep = env
    add_event()
    run(FakeEx(), sleep)                                # событие замечено
    assert len(clock.sent) == 1 and "EPIC: новое событие" in clock.sent[0]
    run(FakeEx(), sleep)                                # ждём — тишина
    assert len(clock.sent) == 1
    clock.t = T_IN
    ex = FakeEx(price=2.0)
    run(ex, sleep)                                      # вход
    assert len(clock.sent) == 2 and "шорт 75" in clock.sent[1] and "стоп 2.6" in clock.sent[1]
    clock.t = T_IN + dd.CHECK_MS + 1_000
    run(ex, sleep)                                      # сверка без событий — тишина
    assert len(clock.sent) == 2
    ex.price = 1.5
    clock.t = T_OUT
    run(ex, sleep)                                      # выход
    assert len(clock.sent) == 3
    assert "закрыта (время)" in clock.sent[2] and "+24.90%" in clock.sent[2]


def test_step_failure_is_reported_once_without_urls(env):
    clock, sleep = env
    add_event()
    clock.t = T_IN
    ex = FakeEx()
    run(ex, sleep)
    clock.sent.clear()
    clock.t = T_OUT

    def boom(*a, **k):
        raise TimeoutError("bingx GET https://open-api-vst.bingx.com/x?signature=abc123 timed out")

    real, ex.fetch_positions = ex.fetch_positions, boom
    run(ex, sleep)
    clock.t = T_OUT + 60_000
    run(ex, sleep)                                      # тот же сбой второй раз — молчим
    assert len(clock.sent) == 1
    assert "сбой шага" in clock.sent[0] and "signature" not in clock.sent[0]
    ex.fetch_positions = real
    clock.t = T_OUT + 120_000
    run(ex, sleep)
    assert len(clock.sent) == 2 and "закрыта" in clock.sent[1]


def test_notifications_go_out_after_state_is_saved(env, monkeypatch):
    clock, sleep = env
    add_event()
    clock.t = T_IN
    seen = []
    monkeypatch.setattr(dd, "send_telegram",
                        lambda text: seen.append(only(L.load())["state"]) or 1)
    run(FakeEx(), sleep)
    assert seen == ["open"]                             # к моменту отправки сделка уже в учёте


def test_selftest_sends_nothing(env):
    clock, _sleep = env
    L.root().mkdir(parents=True, exist_ok=True)
    dd.selftest(FakeEx(price=0.1, symbols=("DOGE/USDT:USDT",)), "DOGE/USDT:USDT")
    dd.flush_outbox()
    assert clock.sent == []


def test_send_telegram_needs_token_and_admins(monkeypatch):
    import urllib.request

    calls = []

    class Resp:
        def read(self):
            return b"{}"

    def fake_urlopen(url, data=None, timeout=None):
        calls.append((url, data))
        if b"chat_id=2" in data:
            raise OSError("сеть")
        return Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    real = dd.send_telegram                             # здесь без подмены: настоящая функция
    monkeypatch.delenv("TELEGRAM_ADMIN_IDS", raising=False)
    assert real("привет") == 0 and calls == []          # без списка админов сеть не трогаем
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t0ken")
    monkeypatch.setenv("TELEGRAM_ADMIN_IDS", "1, 2,3")
    assert real("привет") == 2 and len(calls) == 3      # сбой одного не мешает остальным
    assert calls[0][0] == "https://api.telegram.org/bott0ken/sendMessage"


def test_watchdog_alerts_once_when_collector_goes_silent(env):
    clock, sleep = env
    clock.collector_age = dd.STALE_MS - 1_000
    run(FakeEx(), sleep)
    assert clock.sent == []                             # 29 минут — ещё не тревога
    clock.collector_age = 45 * 60_000
    run(FakeEx(), sleep)
    run(FakeEx(), sleep)                                # второй такт молчит: флаг уже стоит
    assert len(clock.sent) == 1 and "не читал ленту уже 45 мин" in clock.sent[0]
    assert (L.root() / "COLLECTOR_STALE").exists()
    clock.collector_age = 60_000
    run(FakeEx(), sleep)
    assert len(clock.sent) == 2 and "снова читает ленту" in clock.sent[1]
    assert not (L.root() / "COLLECTOR_STALE").exists()


def test_watchdog_treats_missing_poll_state_as_silent(env):
    clock, sleep = env
    clock.collector_age = None                          # сборщик не читал ленту ни разу
    run(FakeEx(), sleep)
    assert len(clock.sent) == 1 and "ни разу" in clock.sent[0]


def test_collector_age_reads_poll_state(env):
    clock, _sleep = env
    L.root().mkdir(parents=True, exist_ok=True)
    assert REAL_AGE() is None
    seen = datetime.fromtimestamp((clock.t - 40 * 60_000) / 1000, timezone.utc)
    (L.root() / "poll_state.json").write_text(json.dumps({"last_ok": seen.isoformat()}))
    assert REAL_AGE() == 40 * 60_000
    (L.root() / "poll_state.json").write_text("{битый файл")
    assert REAL_AGE() is None


def test_tick_writes_heartbeat(env):
    clock, sleep = env
    run(FakeEx(), sleep)
    assert int((L.root() / "demo_heartbeat").read_text()) == clock.t


def _settlement(px, qty=75.0, tm="2027-01-21T03:39:21.000Z"):
    entry = {"filledTm": "2027-01-15T10:00:01.000Z", "side": "SELL", "positionSide": "SHORT",
             "price": "2.0", "volume": str(qty), "commission": "-0.075"}
    return [entry, {"filledTm": tm, "side": "BUY", "positionSide": "SHORT", "price": str(px),
                    "volume": str(qty), "commission": "-0.04"}]


def test_perp_delisted_on_bingx_is_settled_from_raw_fills(env):
    clock, sleep = env
    add_event()
    clock.t = T_IN
    ex = FakeEx(price=2.0)
    run(ex, sleep)
    ex.delist(SYM, _settlement(0.9))                    # как MOVR: биржа закрыла шорт сама
    sent = len(ex.sent)
    clock.t = T_IN + dd.CHECK_MS + 1_000
    row = only(run(ex, sleep)[0])
    assert row["state"] == "closed" and row["how"] == "перп снят с BingX"
    assert row["exit_px"] == 0.9 and row["gross"] == pytest.approx(0.55)
    assert row["net"] == pytest.approx(0.55 - (0.075 + 0.04) / 150.0)
    closed_at = datetime(2027, 1, 21, 3, 39, 21, tzinfo=timezone.utc)
    assert row["exit_ts"] == int(closed_at.timestamp() * 1000)
    assert ex.raw_calls[0]["symbol"] == "EPIC-USDT"
    assert len(ex.sent) == sent and not ex.cancelled     # ни ордеров, ни снятий
    assert "перп снят с BingX" in clock.sent[-1] and L.open_positions() == []


def test_delisted_perp_waits_for_exchange_answer(env):
    clock, sleep = env
    add_event()
    clock.t = T_IN
    ex = FakeEx(price=2.0)
    run(ex, sleep)
    ex.delist(SYM, _settlement(0.9))
    ex.raw_fail = True
    clock.t = T_IN + dd.CHECK_MS + 1_000
    row = only(run(ex, sleep)[0])
    assert row["state"] == "open" and "TimeoutError" in row["last_error"]   # итог без цены не пишем
    ex.raw_fail = False
    clock.t += dd.CHECK_MS + 1_000
    row = only(run(ex, sleep)[0])
    assert row["state"] == "closed" and row["exit_px"] == 0.9 and "last_error" not in row


def test_delisted_perp_at_exit_time_sends_no_orders(env):
    clock, sleep = env
    add_event()
    clock.t = T_IN
    ex = FakeEx(price=2.0)
    run(ex, sleep)
    ex.delist(SYM, _settlement(2.1))
    sent = len(ex.sent)
    clock.t = T_OUT
    row = only(run(ex, sleep)[0])
    assert row["how"] == "перп снят с BingX" and row["gross"] == pytest.approx(-0.05)
    assert len(ex.sent) == sent


def test_market_id():
    assert dd.market_id("MOVR/USDT:USDT") == "MOVR-USDT"
    assert dd.market_id("1000PEPE/USDT:USDT") == "1000PEPE-USDT"


# ───────────────────────── плечо 1x и ликвидация (поправка 25.12) ─────────────────────────

def test_short_leverage_is_one_before_the_order(env):
    clock, sleep = env
    add_event()
    clock.t = T_IN
    ex = FakeEx(price=2.0)
    row = only(run(ex, sleep)[0])
    assert ex.lev_sets == [("SHORT", 1, 0)]             # до первого ордера и только шорт
    assert ex.lev == {"LONG": 20, "SHORT": 1} and row["state"] == "open"


@pytest.mark.parametrize("mode", ["ignore", "refuse"])
def test_no_entry_without_confirmed_leverage(env, mode):
    clock, sleep = env
    add_event()
    clock.t = T_IN
    ex = FakeEx(price=2.0)
    ex.lev_mode = mode                                  # биржа промолчала или отказала
    row = only(run(ex, sleep)[0])
    assert row["state"] == "pending" and "RuntimeError" in row["last_error"] and not ex.sent
    assert L.open_positions() == [] and "сбой шага" in clock.sent[-1]
    clock.t = T_IN + dd.GRACE_MS + 1_000
    assert only(run(ex, sleep)[0])["state"] == "skipped" and not ex.sent


def test_entry_after_unread_leverage_change(env):
    clock, sleep = env
    add_event()
    clock.t = T_IN
    ex = FakeEx(price=2.0)
    ex.lev_mode = "blind"                               # сменить вышло, перечитать — нет: не входим
    assert only(run(ex, sleep)[0])["state"] == "pending" and not ex.sent
    ex.lev_mode = "ok"
    clock.t = T_IN + 60_000                             # следующий такт видит 1x и входит
    assert only(run(ex, sleep)[0])["state"] == "open" and len(ex.lev_sets) == 1


def test_leverage_stays_one_after_the_trade(env):
    clock, sleep = env
    add_event()
    clock.t = T_IN
    ex = FakeEx(price=2.0)
    run(ex, sleep)
    ex.pos[(SYM, "SHORT")] += 40.0                      # executor открыл свой шорт той же монеты
    clock.t = T_OUT
    row = only(run(ex, sleep)[0])
    assert row["state"] == "closed" and ex.pos[(SYM, "SHORT")] == 40.0
    assert ex.lev["SHORT"] == 1 and len(ex.lev_sets) == 1     # 20x убило бы его на +4%


def test_liquidation_is_called_liquidation(env):
    clock, sleep = env
    add_event()
    clock.t = T_IN
    ex = FakeEx(price=2.0)
    run(ex, sleep)
    clock.t = T_IN + 2 * H
    ex.liquidate(2.1)                                   # как HEI 08.12: +5% при плече 20x
    row = only(run(ex, sleep)[0])
    assert row["state"] == "closed" and row["how"] == "ликвидация"
    assert row["gross"] == pytest.approx(-0.05) and "закрыта (ликвидация)" in clock.sent[-1]


def test_liquidation_before_delisting_is_not_blamed_on_delisting(env):
    clock, sleep = env
    add_event()
    clock.t = T_IN
    ex = FakeEx(price=2.0)
    run(ex, sleep)
    ex.liquidate(2.1)                                   # Mac спал: увидели, когда перпа уже нет
    ex.delist(SYM, _settlement(2.1))
    clock.t = T_IN + 9 * H
    assert only(run(ex, sleep)[0])["how"] == "ликвидация"


@pytest.mark.parametrize("fail, how", [
    (False, "закрыта вне скрипта"),
    (True, "закрыта вне скрипта; причину биржа не отдала"),
])
def test_unknown_close_is_not_called_liquidation(env, fail, how):
    clock, sleep = env
    add_event()
    clock.t = T_IN
    ex = FakeEx(price=2.0)
    run(ex, sleep)
    ex.liquidate(1.9)
    ex.income, ex.income_fail = [], fail                # закрыли руками или не ответила биржа
    clock.t = T_IN + 2 * H
    row = only(run(ex, sleep)[0])
    assert row["state"] == "closed" and row["how"] == how


def test_selftest_uses_one_x(env):
    L.root().mkdir(parents=True, exist_ok=True)
    ex = FakeEx(price=0.1, symbols=("DOGE/USDT:USDT",))
    out = dd.selftest(ex, "DOGE/USDT:USDT")
    assert ex.lev_sets == [("SHORT", 1, 0)] and out["плечо"] == 1


def test_selftest_leaves_no_record_if_leverage_is_refused(env):
    L.root().mkdir(parents=True, exist_ok=True)
    ex = FakeEx(price=0.1, symbols=("DOGE/USDT:USDT",))
    ex.lev_mode = "refuse"
    with pytest.raises(RuntimeError):
        dd.selftest(ex, "DOGE/USDT:USDT")
    assert not ex.sent and "selftest" not in L.load()


# ───────────────────────── листинги (№36-Д) ─────────────────────────

L_IN = T_REL + 24 * H
L_OUT = L_IN + 7 * 24 * H


def add_listing(token="EPIC", why="", ann="upbit7001", src="upbit"):
    L.root().mkdir(parents=True, exist_ok=True)
    with open(L.root() / "listing_events.jsonl", "a") as f:
        f.write(json.dumps({"kind": "listing", "src": src, "ann": ann, "token": token,
                            "sym": None if why else token + "USDT", "why": why, "release": T_REL,
                            "t_in": L_IN, "t_out": L_OUT}) + "\n")


def test_listing_short_enters_after_a_day_and_leaves_after_a_week(env):
    clock, sleep = env
    add_listing()
    ex = FakeEx(price=2.0)
    assert only(run(ex, sleep)[0])["state"] == "pending" and not ex.sent
    assert "EPIC (листинг Upbit): новое событие" in clock.sent[-1]
    clock.t = L_IN - 30_000
    row = only(run(ex, sleep)[0])
    assert clock.t >= L_IN and row["state"] == "open" and row["stop_px"] == pytest.approx(2.6)
    assert ex.sent[0]["qty"] == 75.0 and ex.lev["SHORT"] == 1
    assert ex.sent[0]["params"]["clientOrderID"] == "rsiDupbit7001EPIC"
    ex.price = 1.5
    clock.t = L_OUT - 10_000
    row = only(run(ex, sleep)[0])
    assert row["state"] == "closed" and row["how"] == "время"
    assert row["gross"] == pytest.approx(0.25) and ex.pos[(SYM, "SHORT")] == 0.0
    assert "EPIC (листинг Upbit): закрыта" in clock.sent[-1]


@pytest.mark.parametrize("late_min, state", [(40, "open"), (61, "skipped")])
def test_listing_entry_may_be_an_hour_late(env, late_min, state):
    clock, sleep = env
    add_listing()
    clock.t = L_IN + late_min * 60_000                  # Mac спал в минуту входа
    assert only(run(FakeEx(), sleep)[0])["state"] == state


def test_listing_without_perp_is_silent(env):
    clock, sleep = env
    add_listing(why="нет перпа Binance")
    assert run(FakeEx(), sleep)[0] == {} and clock.sent == []


def test_status_counts_the_two_rules_separately(env, capsys):
    row = {"ann": "a", "state": "closed", "t_in": T_IN, "t_out": T_OUT, "how": "время",
           "entry_px": 2.0, "exit_px": 1.5, "qty": 75.0}
    L.save({"a": {**row, "token": "HEI", "net": -0.30},
            "b": {**row, "token": "STRK", "net": 0.25, "kind": "listing", "src": "upbit"}})
    dd.cmd_status(None)
    out = capsys.readouterr().out
    assert "после делистингов (№30-Д): закрыто сделок 1, средний итог -30.00%" in out
    assert "после листингов (№36-Д): закрыто сделок 1, средний итог +25.00%" in out


def test_executor_does_not_touch_the_demo_share(fresh_db, tmp_path, monkeypatch):
    """Hedge сливает шорты одной монеты. Стоп executor сработал, осталась доля замера: по журналу
    executor закрывать нечего, и его сделка считается плоской."""
    from app.v2 import bingx_executor as bx

    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    ex = FakeEx()
    ex.pos[(SYM, "SHORT")] = 75.0
    t = {"signal_id": 1, "symbol": SYM, "side": "SHORT"}
    assert bx._position_qty(ex, SYM, "SHORT") == 75.0 and bx._flat_sids(ex, [t]) == set()
    L.save({"a:EPIC": {"state": "open", "symbol": SYM, "qty": 75.0}})
    assert bx._position_qty(ex, SYM, "SHORT") == 0.0 and bx._flat_sids(ex, [t]) == {1}
    assert bx._close_position(ex, t, 40.0) == 0.0 and not ex.sent
    ex.pos[(SYM, "SHORT")] = 115.0                      # позиция executor жива рядом с нашей
    assert bx._position_qty(ex, SYM, "SHORT") == 40.0 and bx._flat_sids(ex, [t]) == set()
    assert L.share(SYM, "LONG") == 0.0
