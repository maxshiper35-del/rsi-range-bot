"""Сборщик и отчёт замера №30 (scripts/delist_forward.py): простой сборщика не должен
выглядеть как отставание ленты Binance (поправка 29.11.2026). Сети в тестах нет."""
from __future__ import annotations

import json

import pandas as pd
import pytest

from scripts import delist_forward as f


def _now():
    return pd.Timestamp.now(tz="UTC")


def _ms(ts) -> int:
    return int(ts.timestamp() * 1000)


def _feed(*arts):
    return {"data": {"catalogs": [{"articles": [
        {"code": c, "title": t, "releaseDate": r} for c, t, r in arts]}]}}


def _rows(name):
    return f.jl_read(name)


@pytest.fixture
def collector(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    box = {"feed": _feed()}
    monkeypatch.setattr(f, "get", lambda url, tries=3: box["feed"])
    monkeypatch.setattr(f, "live_perps", lambda: {"EPICUSDT"})
    monkeypatch.setattr(f, "snapshot", lambda ev, kind: None)
    return box


def test_poll_records_previous_poll_and_marks_live(collector):
    old = ("a-old", "Notice of Removal of Spot Trading Pairs - 2027-01-10", _ms(_now()) - 10**9)
    collector["feed"] = _feed(old)
    f.cmd_poll(None)                                    # первый запуск: только запоминает ленту
    assert _rows("articles.jsonl") == []
    assert json.loads((f.froot() / "poll_state.json").read_text())["last_ok"]

    fresh = ("b-new", "Binance Will Delist EPIC on 2027-02-01",
             _ms(_now() - pd.Timedelta(minutes=4)))
    collector["feed"] = _feed(old, fresh)
    f.cmd_poll(None)
    art, ev = _rows("articles.jsonl")[0], _rows("events.jsonl")[0]
    assert art["code"] == "b-new" and art["prev_poll"] and f.live(art)
    assert ev["token"] == "EPIC" and ev["sym"] == "EPICUSDT" and f.live(ev)


def test_article_seen_after_downtime_is_not_live(collector):
    old = ("a-old", "Notice of Removal of Spot Trading Pairs - 2027-01-10", _ms(_now()) - 10**9)
    collector["feed"] = _feed(old)
    f.cmd_poll(None)
    # сборщик стоял двое суток: прошлый удачный опрос давно
    (f.froot() / "poll_state.json").write_text(
        json.dumps({"last_ok": (_now() - pd.Timedelta(days=2)).isoformat()}))
    missed = ("c-missed", "Binance Will Delist EPIC on 2027-02-01",
              _ms(_now() - pd.Timedelta(hours=30)))
    collector["feed"] = _feed(old, missed)
    f.cmd_poll(None)
    art, ev = _rows("articles.jsonl")[0], _rows("events.jsonl")[0]
    assert not f.live(art) and not f.live(ev)           # в учёт идёт, но не как «увидена вживую»
    # следующий опрос уже считается работающим сборщиком
    last = pd.Timestamp(json.loads((f.froot() / "poll_state.json").read_text())["last_ok"])
    assert _now() - last < pd.Timedelta(minutes=1)


def test_legacy_rows_without_prev_poll_are_not_live():
    row = {"first_seen": "2026-11-20T17:21:16+00:00", "release": 1794978000000}
    assert not f.live(row)
    assert not f.live({**row, "prev_poll": None})


def test_gap_threshold_is_fifteen_minutes():
    seen = pd.Timestamp("2027-01-15T10:00:00+00:00")
    row = {"first_seen": seen.isoformat()}
    assert f.live({**row, "prev_poll": (seen - pd.Timedelta(minutes=15)).isoformat()})
    assert not f.live({**row, "prev_poll": (seen - pd.Timedelta(minutes=16)).isoformat()})


def test_report_lag_ignores_downtime(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    t0 = pd.Timestamp("2027-01-15T08:00:00+00:00")

    def art(code, lag_min, prev_min):
        seen = t0 + pd.Timedelta(minutes=lag_min)
        row = {"code": code, "title": "x", "release": _ms(t0), "first_seen": seen.isoformat()}
        if prev_min is not None:
            row["prev_poll"] = (seen - pd.Timedelta(minutes=prev_min)).isoformat()
        return row

    for row in (art("legacy", 3621, None), art("live1", 4, 5), art("live2", 6, 5),
                art("after-sleep", 500, 480)):
        f.jl_add("articles.jsonl", row)
    f.cmd_report(None)
    out = capsys.readouterr().out
    assert "медиана 5 мин, макс 6" in out and "по 2 статьям" in out
    assert "не в счёт отставания: 2" in out


def test_report_fast_variant_only_for_live_events(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    t0 = pd.Timestamp("2026-10-15T08:30:00+00:00")     # событие уже закрыто: делистинг в прошлом
    seen = t0 + pd.Timedelta(minutes=3)
    base = {"sym": "EPICUSDT", "release": _ms(t0), "first_seen": seen.isoformat(),
            "delist": "2026-10-20"}
    f.jl_add("events.jsonl", {**base, "ann": "A", "token": "EPIC",
                              "prev_poll": (seen - pd.Timedelta(minutes=5)).isoformat()})
    f.jl_add("events.jsonl", {**base, "ann": "B", "token": "QUICK"})      # увидено после простоя
    monkeypatch.setattr(f, "klines_1m", lambda sym, a, b: object())
    monkeypatch.setattr(f, "funding", lambda sym, a, b: pd.Series(dtype=float))
    monkeypatch.setattr(f.m, "alive", lambda m1, t: True)
    monkeypatch.setattr(f.m, "short_1m", lambda *a: {"net": 0.1, "how": "время"})
    monkeypatch.setattr(f.d, "cluster_ci", lambda v, col: (0.0, 0.2))
    f.cmd_report(None)
    led = pd.read_pickle(f.froot() / "ledger.pkl").set_index("token")
    assert led.loc["EPIC", "net"] == 0.1 and led.loc["QUICK", "net"] == 0.1   # главный — у обоих
    assert led.loc["EPIC", "net_fast"] == 0.1 and pd.isna(led.loc["QUICK", "net_fast"])
    assert "быстрый: +10.00% (n 1)" in capsys.readouterr().out


def test_empty_feed_is_a_failed_poll(collector):
    old = ("a-old", "Notice of Removal of Spot Trading Pairs - 2027-01-10", _ms(_now()) - 10**9)
    collector["feed"] = _feed(old)
    f.cmd_poll(None)
    before = (f.froot() / "poll_state.json").read_text()
    collector["feed"] = {"data": {"catalogs": []}}      # формат сменился или доступ закрыт
    with pytest.raises(SystemExit):
        f.cmd_poll(None)
    assert (f.froot() / "poll_state.json").read_text() == before     # опрос не засчитан
    collector["feed"] = _feed()                          # раздел есть, статей нет — то же самое
    with pytest.raises(SystemExit):
        f.cmd_poll(None)


def test_collector_watches_demo_heartbeat(tmp_path, monkeypatch):
    from scripts import delist_demo as demo

    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    sent = []
    monkeypatch.setattr(demo, "send_telegram", lambda text: sent.append(text) or 1)
    monkeypatch.setattr(demo, "_load_env", lambda: None)
    now = _now()
    f.watch_demo(now)
    assert sent == []                                   # пульса нет — демо не ставили, молчим
    beat = f.froot() / "demo_heartbeat"
    beat.write_text(str(_ms(now - pd.Timedelta(minutes=2))))
    f.watch_demo(now)
    assert sent == []                                   # пульс свежий
    beat.write_text(str(_ms(now - pd.Timedelta(minutes=20))))
    f.watch_demo(now)
    f.watch_demo(now)                                   # повтор молчит: флаг стоит
    assert len(sent) == 1 and "не работает уже 20 мин" in sent[0]
    beat.write_text(str(_ms(now)))
    f.watch_demo(now)
    assert len(sent) == 2 and "снова работает" in sent[1]
    assert not (f.froot() / "DEMO_STALE").exists()


def test_watchdog_failure_does_not_break_collector(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    (f.froot() / "demo_heartbeat").write_text("не число")
    f.watch_demo(_now())                                # не бросает
    assert "сторож демо" in capsys.readouterr().out


def _bars(vol):
    idx = pd.date_range("2026-10-15T09:00:00+00:00", periods=60, freq="min")
    return pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "vol": vol}, index=idx)


def test_late_sym_finds_perp_by_candles(monkeypatch):
    t0 = pd.Timestamp("2026-10-15T08:30:00+00:00")
    late = {"token": "PNUT", "sym": None, "first_seen": "2026-10-17T19:47:00+00:00",
            "prev_poll": "2026-10-15T03:48:00+00:00"}
    asked = []

    def klines(sym, a, b):
        asked.append(sym)
        if sym == "PNUTUSDT":
            raise RuntimeError("HTTP 400")              # такого перпа нет
        return _bars(5.0)

    monkeypatch.setattr(f, "klines_1m", klines)
    assert f.late_sym(late, t0) == "1000PNUTUSDT" and asked == ["PNUTUSDT", "1000PNUTUSDT"]
    monkeypatch.setattr(f, "klines_1m", lambda sym, a, b: _bars(0.0))
    assert f.late_sym(late, t0) is None                 # свечи есть, оборота нет — перп мёртв
    live = {**late, "first_seen": "2026-10-15T08:33:00+00:00",
            "prev_poll": "2026-10-15T08:28:00+00:00"}
    asked.clear()
    monkeypatch.setattr(f, "klines_1m", klines)
    assert f.late_sym(live, t0) is None and asked == []  # увидено вживую без перпа — не событие


def test_report_counts_event_missed_during_downtime(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    t0 = pd.Timestamp("2026-10-15T08:30:00+00:00")
    base = {"sym": None, "release": _ms(t0), "delist": "2026-10-16"}
    f.jl_add("events.jsonl", {**base, "ann": "A", "token": "PNUT",        # сборщик стоял
                              "first_seen": "2026-10-17T19:47:00+00:00",
                              "prev_poll": "2026-10-15T03:48:00+00:00"})
    f.jl_add("events.jsonl", {**base, "ann": "B", "token": "GLMR",        # вживую, перпа не было
                              "first_seen": "2026-10-15T08:33:00+00:00",
                              "prev_poll": "2026-10-15T08:28:00+00:00"})
    monkeypatch.setattr(f, "klines_1m", lambda sym, a, b: _bars(5.0))
    monkeypatch.setattr(f, "funding", lambda sym, a, b: pd.Series(dtype=float))
    monkeypatch.setattr(f.m, "alive", lambda m1, t: True)
    monkeypatch.setattr(f.m, "short_1m", lambda *a: {"net": 0.06, "how": "время"})
    monkeypatch.setattr(f.d, "cluster_ci", lambda v, col: (0.0, 0.1))
    f.cmd_report(None)
    led = pd.read_pickle(f.froot() / "ledger.pkl")
    assert list(led["token"]) == ["PNUT"] and led["net"].iloc[0] == 0.06
    assert pd.isna(led["net_fast"].iloc[0])             # простой — быстрого варианта нет
    assert "найден по свечам" in capsys.readouterr().out
