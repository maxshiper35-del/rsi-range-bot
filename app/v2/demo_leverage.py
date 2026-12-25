"""Плечо на демо-счёте BingX: 1x для всех сделок (решение владельца 25.12.2026).

По умолчанию BingX даёт монете изолированную маржу и 20x. Проба 25.12 на DOGE: шорт с 20x биржа
ликвидирует уже на +4.2% от входа, с 1x — на +98%. Стоп дальше этого при 20x сработать не успевает:
за 60 суток на счёте 26 ликвидаций, четыре из этих сделок в журнале закрылись в плюс.

Плечо — настройка символа и стороны (LONG/SHORT отдельно). Ордер и позиция берут его оттуда: у
ждущего триггера и у открытой позиции оно меняется вместе с настройкой, залог биржа добавляет сама
(та же проба). Поэтому ставить можно и до входа, и после. Обратно не возвращаем: 20x на этом счёте
не нужны никому.

Пользуются executor (app/v2/bingx_executor.py) и демо-шорт по делистингам (scripts/delist_demo.py):
счёт у них общий. Без тяжёлых импортов — биржа приходит аргументом.
"""
from __future__ import annotations

LEVERAGE = 1


def current(ex, symbol: str, side: str) -> int:
    """Плечо стороны символа, как его видит биржа (0 — не сказала)."""
    data = ex.fetch_leverage(symbol) or {}
    return int(data.get("longLeverage" if side == "LONG" else "shortLeverage") or 0)


def ensure(ex, symbol: str, side: str) -> bool:
    """Поставить 1x, если стоит другое, и перечитать с биржи. -> пришлось ли менять.
    Биржа отказала, промолчала или не ответила — исключение: что дальше, решает вызывающий."""
    if current(ex, symbol, side) == LEVERAGE:
        return False
    ex.set_leverage(LEVERAGE, symbol, params={"side": side})
    got = current(ex, symbol, side)
    if got != LEVERAGE:
        raise RuntimeError(f"плечо {side} на бирже {got}x вместо {LEVERAGE}x")
    return True
