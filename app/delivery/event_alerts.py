"""event_alerts.py — рассылка событий Binance (app/brain/exchange_events.py): канал, затем личка.

Правила доставки:
- канал — один раз. Метка ставится до отправки: обрыв на самой отправке повторно не шлём, админам
  уходит ERROR — дубль в публичном канале хуже ручной проверки (как у сигналов, publication.py);
- личка — не больше одного раза на человека. Захват строки — до отправки: Telegram у нас часто
  отвечает таймаутом уже ПОСЛЕ доставки, и повтор слал бы одно и то же каждую минуту;
- повторяем только то, что точно не ушло: соединения не было вовсе (нет сети, DNS);
- мьют (/notify) — не шлём совсем, тихие часы — шлём, когда кончатся, но не позже суток.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime

from app.brain import exchange_events as ee
from app.delivery import payments, templates

log = logging.getLogger("bot")
FAILS_TO_ALERT = 12                              # час без ленты при опросе раз в 5 минут


class FeedPoll:
    """Когда опрашивать ленту и когда её молчание — уже повод для тревоги."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._last: float | None = None
        self.fails = 0

    def due(self) -> bool:
        if self._last is not None and self._clock() - self._last < ee.POLL_EVERY_S:
            return False
        self._last = self._clock()
        return True

    def failed(self, err: Exception) -> None:
        """Разовый сбой — строка в лог. Каждый час молчания подряд — исключение: его поднимет
        админам MaintenanceGuard, иначе бот ослеп бы незаметно."""
        self.fails += 1
        log.info("события Binance: лента не прочиталась (%d подряд): %s", self.fails, err)
        if self.fails % FAILS_TO_ALERT == 0:
            raise RuntimeError(f"лента объявлений Binance не читается {self.fails} раз подряд "
                               f"(последнее: {err})") from err


def never_sent(e: Exception) -> bool:
    """Запрос точно не дошёл до Telegram: соединение не установилось. Таймаут сюда не входит."""
    s = f"{type(e).__name__} {e}"
    return "ClientConnector" in s or "Cannot connect to host" in s


async def _to_channel(ev: dict, text: str,
                      post: Callable[[str], Awaitable[int]] | None) -> bool:
    """Пост в канал. -> False, если связи с Telegram не было: повторим всё следующим тактом."""
    eid = ev["id"]
    if post is None:
        await asyncio.to_thread(ee.set_channel, eid, "off")
        return True
    await asyncio.to_thread(ee.set_channel, eid, "sending")
    try:
        msg_id = await post(text)
    except Exception as e:                              # noqa: BLE001 — канал не роняет личку
        if never_sent(e):
            await asyncio.to_thread(ee.set_channel, eid, None)
            log.info("событие Binance #%s: нет связи с Telegram, повторю", eid)
            return False
        await asyncio.to_thread(ee.set_channel, eid, "failed")
        log.error("событие Binance #%s: пост в канал не ушёл: %s", eid, e)
        return True
    await asyncio.to_thread(ee.set_channel, eid, "sent", msg_id)
    log.info("событие Binance #%s (%s): пост в канал OK (msg_id=%s)", eid, ev["coins"], msg_id)
    return True


async def deliver_pending(now: datetime, open_rows: list, user_ids: list[int], *,
                          post_channel: Callable[[str], Awaitable[int]] | None,
                          send_dm: Callable[[int, str], Awaitable[object]],
                          is_dead: Callable[[Exception], bool], pause_s: float = 0.05) -> int:
    """Разослать всё, что ещё не разослано. post_channel=None — канал выключен. -> личек ушло."""
    sent = 0
    for ev in await asyncio.to_thread(ee.pending):
        eid, channel = ev["id"], ev["channel"]
        text = templates.render_exchange_event(ev, open_rows)
        if channel == "sending":
            channel = "failed"
            await asyncio.to_thread(ee.set_channel, eid, channel)
            log.error("событие Binance #%s: пост в канал прервался на отправке и мог уйти — "
                      "повторно не шлю, проверьте канал", eid)
        if ee.expired(ev, now):
            await asyncio.to_thread(ee.finish, eid)
            log.info("событие Binance #%s: сутки прошли, рассылка закрыта", eid)
            continue
        if channel is None and not await _to_channel(ev, text, post_channel):
            return sent
        waiting = 0
        for uid in await asyncio.to_thread(ee.dm_todo, eid, user_ids):
            muted = (await asyncio.to_thread(payments.notify_prefs, uid))["muted"]
            if not muted and await asyncio.to_thread(payments.is_signal_suppressed, uid, now.hour):
                waiting += 1                            # тихие часы: дождёмся их конца
                continue
            if not await asyncio.to_thread(ee.claim_dm, eid, uid) or muted:
                continue
            try:
                await send_dm(uid, text)
                sent += 1
            except Exception as e:                      # noqa: BLE001 — один не роняет остальных
                if never_sent(e):
                    await asyncio.to_thread(ee.release_dm, eid, uid)
                    log.info("событие Binance #%s: нет связи с Telegram, повторю", eid)
                    return sent
                log.warning("событие Binance #%s -> %s: %s", eid, uid, e)
                if is_dead(e):
                    await asyncio.to_thread(payments.mark_blocked, uid)
            await asyncio.sleep(pause_s)
        if not waiting:
            await asyncio.to_thread(ee.finish, eid)
            log.info("событие Binance #%s: рассылка закончена", eid)
    return sent
