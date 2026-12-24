"""Статистика после комиссий (25.12.2026): колонка signals.net_r и app/brain/costs.py."""
from __future__ import annotations

import pytest


def _ins(db, sid: int, entry: float, stop: float, r, status: str = "stopped",
         filled: str | None = "2026-12-01T01:00:00+00:00") -> None:
    db.execute(
        "INSERT INTO signals(id, symbol, side, timeframe, entry, stop, risk_reward, confidence, "
        "snapshot_json, status, created_at, filled_at, closed_at, result_r) VALUES "
        "(?, 'BTC/USDT:USDT', ?, '1h', ?, ?, 2.0, 0.7, '{}', ?, ?, ?, ?, ?)",
        (sid, "LONG" if stop < entry else "SHORT", entry, stop, status,
         f"2026-12-01T00:00:{sid % 60:02d}+00:00", filled, f"2026-12-02T00:00:{sid % 60:02d}+00:00",
         r))


def test_fee_grows_when_stop_is_closer():
    from app.brain import costs
    assert costs.fee_r(100, 98) == pytest.approx(0.055)          # 0.11% объёма при стопе 2%
    assert costs.fee_r(100, 99) == pytest.approx(0.11)           # стоп вдвое ближе — вдвое больше
    assert costs.fee_r(100, 102) == pytest.approx(0.055)         # шорт считается так же
    assert costs.net_r(-1.0, 100, 98) == pytest.approx(-1.055)
    assert costs.net_r(None, 100, 98) is None and costs.net_r(0.0, 100, 98, "expired") == 0.0
    assert costs.fee_r(100, 100) == 0.0                          # битая строка не роняет экран


def test_db_column_equals_python_formula(fresh_db):
    """Одна формула в двух местах: SQL (миграция 035) и costs.net_r не расходятся."""
    from app.brain import costs
    cases = [(1, 100, 98, 1.5, "stopped"), (2, 0.0384, 0.0379, -1.0, "stopped"),
             (3, 789.5, 799.96, 2.2, "tp1"), (4, 100, 90, 0.0, "expired"),
             (5, 50, 49, None, "open")]
    for sid, entry, stop, r, status in cases:
        _ins(fresh_db, sid, entry, stop, r, status)
    for sid, entry, stop, r, status in cases:
        got = fresh_db.query_one("SELECT net_r, result_r FROM signals WHERE id=?", (sid,))
        assert got["result_r"] == r                              # результат по цене не тронут
        want = costs.net_r(r, entry, stop, status)
        assert got["net_r"] == (pytest.approx(want) if want is not None else None), sid


def test_shadow_without_entry_has_no_fee(fresh_db):
    _ins(fresh_db, 1, 100, 98, 0.0, "rejected", filled=None)     # тень, входа не было
    _ins(fresh_db, 2, 100, 98, 1.0, "rejected")
    assert [r["net_r"] for r in fresh_db.query("SELECT net_r FROM signals ORDER BY id")] == [
        0.0, pytest.approx(0.945)]


def test_public_totals_agree_everywhere(fresh_db):
    """Итог после комиссий один и тот же в /stats, на кривой, по монетам и в списке сделок."""
    import json

    from app.brain import journal
    from app.webapp import app as flask_app
    for sid, r in ((1, 2.0), (2, -1.0), (3, 0.03)):
        _ins(fresh_db, sid, 100, 98, r)
    st = journal.stats()
    assert st["total_r"] == pytest.approx(1.03 - 3 * 0.055) and st["trades"] == 3
    assert st["wins"] == 1                                       # +0.03R комиссию не окупили
    assert sum(journal.equity_series()) == pytest.approx(st["total_r"])
    assert journal.stats_by_symbol()["BTC/USDT:USDT"]["total_r"] == st["total_r"]
    with flask_app.test_client() as c:
        page = json.loads(c.get("/api/trades?limit=10").get_data(as_text=True))
        stats = json.loads(c.get("/api/stats").get_data(as_text=True))
    assert page["sum_r"] == pytest.approx(st["total_r"], abs=0.006) and page["wins"] == 1
    assert stats["r_all"] == [2.0, -1.0, 0.03]                   # сырьё симулятора — до комиссий


def test_trackrecord_csv_keeps_price_result(fresh_db):
    """CSV — исходные данные: его sha256 публиковались, колонки и result_r прежние."""
    from app.brain import journal
    from app.delivery import bot
    _ins(fresh_db, 1, 100, 98, 1.5)
    head, row = bot.build_trackrecord_csv(journal.export_public_trades()).decode().splitlines()
    assert head.split(",") == list(bot._TRACKRECORD_COLS) and "net_r" not in head
    assert ",stopped,1.5," in row
    assert "до комиссий" in bot.TRACKRECORD_GROSS_LINE


def test_result_post_leads_with_net_and_shows_price_result():
    from app.delivery import templates
    c = {"id": 9, "symbol": "BTC/USDT:USDT", "side": "LONG", "timeframe": "1h",
         "status": "stopped", "result_r": -1.0, "net_r": -1.055, "price_move_pct": -2.0}
    txt = templates.render_result(c, streak={"n": 10, "sum_r": 1.2, "wins": 5})
    assert f"Результат: <b>{-1.055:+.2f}R</b> после комиссий (-1.00R по цене)" in txt
    assert "после комиссий; % — ход цены без них" in txt and "до комиссий" not in txt


def test_stats_explains_the_switch(fresh_db):
    """Итог за всё время уменьшился в один день — /stats и табло канала говорят почему."""
    from app.brain import journal
    from app.delivery import bot
    _ins(fresh_db, 1, 100, 98, 1.5)
    st = journal.stats()
    for txt in (bot.format_stats(st), bot.format_channel_live_board(st, {})):
        assert "С 25.12.2026 вычитаем комиссии" in txt and "после комиссий" in txt
