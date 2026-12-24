-- Результат сделки после комиссий биржи (решение владельца 25.12.2026: статистика — за вычетом
-- комиссий). signals.net_r — вычисляемая колонка: в неё не пишут, она всегда равна
--   result_r − комиссия в R,
--   комиссия в R = 2 стороны × 0.055% тейкера ÷ ход до стопа (в долях цены входа).
-- Комиссия берётся со всего объёма позиции, поэтому чем ближе стоп, тем больше она в R: при
-- стопе 2% от цены — 0.055R со сделки, при стопе 1% — 0.11R.
--
-- result_r не меняется: это результат по цене, на нём стоят судья, трек-рекорд (CSV и его
-- sha256) и сверка с биржей. Проскальзывание и фандинг в net_r не входят.
-- Входа не было — комиссии нет: истёкшие (expired) и теневые (rejected) без filled_at.
-- Та же формула в Python — app/brain/costs.py; равенство держит тест.
ALTER TABLE signals ADD COLUMN net_r REAL GENERATED ALWAYS AS (
    CASE WHEN result_r IS NULL OR status = 'expired' OR entry = stop
           OR (status = 'rejected' AND filled_at IS NULL) THEN result_r
         ELSE result_r - 0.0011 * entry / ABS(entry - stop) END) VIRTUAL;
