-- Оповещения о событиях Binance (решение владельца 25.12.2026): объявление о делистинге монеты и
-- метка риска Monitoring Tag. Читает app/brain/exchange_events.py, рассылает bot._deliver_events.
--
-- exchange_events — одна строка на статью Binance:
--   kind          — 'delist' (Binance Will Delist …) или 'tag' (Monitoring Tag);
--   code          — код статьи в CMS Binance, по нему же ссылка;
--   coins         — тикеры через запятую;
--   delist_on     — дата снятия со спота из заголовка (только delist);
--   futures_until — когда Binance сама закроет фьючерсы, UTC (из текста статьи; NULL — не нашли);
--   withdraw_until— до какой даты Binance выводит монету (из текста статьи; NULL — не нашли);
--   state         — 'old' (не рассылаем: было до включения или устарело к моменту обнаружения),
--                   'new' (рассылается), 'done';
--   channel       — пост в канале: NULL / 'sending' / 'sent' / 'failed' / 'off'. Метка ставится ДО
--                   отправки: обрыв на самой отправке повторно не шлём (как у сигналов, 029).
-- exchange_event_sends — кому личка уже ушла (или не нужна: мьют): рестарт не шлёт второй раз.
CREATE TABLE exchange_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('delist', 'tag')),
    code TEXT NOT NULL,
    title TEXT NOT NULL,
    coins TEXT NOT NULL,
    released_at TEXT NOT NULL,
    delist_on TEXT,
    futures_until TEXT,
    withdraw_until TEXT,
    seen_at TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'new' CHECK (state IN ('old', 'new', 'done')),
    channel TEXT,
    channel_msg_id INTEGER,
    UNIQUE (kind, code)
);
CREATE TABLE exchange_event_sends (
    event_id INTEGER NOT NULL REFERENCES exchange_events(id),
    tg_id INTEGER NOT NULL,
    sent_at TEXT NOT NULL,
    PRIMARY KEY (event_id, tg_id)
);
