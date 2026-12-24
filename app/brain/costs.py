"""Комиссия биржи в единицах риска (R) — одна формула для всего, что показывает бот.

С 25.12.2026 публичная статистика — после комиссий (решение владельца). В SQL то же самое даёт
вычисляемая колонка signals.net_r (миграция 035); здесь — для значений, которых ещё нет в БД.

Берём тейкера Bybit 0.055% на сторону: вход и стоп бота — рыночные. Проскальзывание и фандинг
не входят: они зависят от монеты и времени в позиции, их модель — в симуляторе Mini App и в
/backtest.
"""
from __future__ import annotations

FEE_SIDE_PCT = 0.055


def fee_r(entry: float, stop: float) -> float:
    """Комиссия за вход и выход в R. Берётся со всего объёма, поэтому ближе стоп — больше R."""
    risk = abs(entry - stop)
    return 2 * FEE_SIDE_PCT / 100 * entry / risk if risk else 0.0


def net_r(result_r: float | None, entry: float, stop: float, status: str = "") -> float | None:
    """Результат сделки после комиссий; None и истёкшие без входа — как есть."""
    if result_r is None or status == "expired":
        return result_r
    return result_r - fee_r(entry, stop)
