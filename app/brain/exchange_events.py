"""exchange_events.py — события на Binance, важные держателю монеты.

ЗАЧЕМ (решение владельца 25.12.2026). Из тридцати проверок стратегий что-то похожее на плюс нашлось
только в событиях: после объявления о делистинге монета чаще всего падает и дальше. Торговать это
бот не предлагает — правило ещё проверяется вперёд (№30). Но само объявление полезно каждому, кто
держит монету, и бот видит его через несколько минут после публикации.

ДВА СОБЫТИЯ:
- delist — «Binance Will Delist X, Y on DATE»: монету убирают со спота Binance;
- tag — «Binance Will Extend the Monitoring Tag to Include X, Y»: метка риска, больше половины
  таких монет потом делистят.
Удаление отдельных пар, маржи, Alpha и фьючерсов событиями не считаются: монета остаётся на бирже.

ИСТОЧНИК — публичная лента объявлений Binance, без ключей. Опрос раз в 5 минут из такта
обслуживания бота. Сборщик замера №30 (scripts/delist_forward.py) — отдельный процесс со своей
регистрацией, здесь он не используется.

НЕ ШЛЁМ: то, что было в ленте до первого запуска, и то, что к моменту обнаружения устарело (Mac мог
быть выключен): делистинг старше трёх суток или с прошедшей датой и метку старше двух суток.
"""
from __future__ import annotations

import html
import json
import re
import urllib.request
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from app import clock, db, runtime

_CMS = "https://www.binance.com/bapi/composite/v1/public/cms/article"
_CATALOG = {"delist": 161, "tag": 49}
_HEADERS = {"User-Agent": "Mozilla/5.0"}
POLL_EVERY_S = 300.0
TAG_FRESH = timedelta(hours=48)
DELIST_FRESH = timedelta(days=3)                 # раньше трёх суток фьючерсы не закрывали
# сколько досылаем: тем, у кого были тихие часы, и всем — если не было связи с Telegram
SEND_WINDOW = timedelta(hours=24)

# Стейблкоины и обёртки: «цена упадёт» к ним не относится, а вывод они проходят через конвертацию
_STABLE = {"USDP", "SUSD", "RENBTC", "BUSD", "TUSD", "USDC", "PAX", "AEUR", "FDUSD", "WBTC"}

# Факты для текста: scripts/measure_event_facts.py, docs/measurements/2026-12-25-event-facts.md.
# Менять только новым расчётом.
FACTS = {
    "delist_n": 63, "delist_years": "2023–2026",
    "first_drop_pct": 16,            # медиана: час публикации -> первый час не раньше 60 мин
    "lower_n": 49, "further_drop_pct": 25,       # дальше, до закрытия фьючерса: ниже / медиана
    "spike_n": 19,                   # по дороге цена подскакивала на 30% и больше
    "tag_n": 123, "tag_delisted_n": 70, "tag_delisted_pct": 57, "tag_days": 50,
    "tagged_before_pct": 95,         # делистинги с 2025 года, у которых метка была раньше
}


def _names(s: str) -> tuple[str, ...]:
    """Тикеры из перечня. Без пробелов, но не обязательно латиницей: на Binance есть и 币安人生."""
    s = re.sub(r"\(.*?\)", "", s)
    parts = re.split(r",\s*and\s+|,\s*|\s+and\s+|\s*&\s*", s)
    return tuple(x.strip() for x in parts if re.fullmatch(r"\S{1,20}", x.strip()))


def parse_title(title: str) -> dict | None:
    """Заголовок статьи -> {'kind', 'coins', 'delist_on'} или None, если это не наше событие."""
    m = re.match(r"^Binance Will Delist (.+?) on (\d{4}-\d{2}-\d{2})", title)
    if m:
        coins = tuple(c for c in _names(m.group(1)) if c.upper() not in _STABLE)
        return {"kind": "delist", "coins": coins, "delist_on": m.group(2)} if coins else None
    m = re.search(r"Extend the Monitoring Tag to (?:Include )?(.+?)"
                  r"(?:,? (?:and )?Remove the .+| on \d{4}-\d{2}-\d{2}.*)$", title)
    if m:
        coins = tuple(c for c in _names(m.group(1)) if c.upper() not in _STABLE)
        return {"kind": "tag", "coins": coins, "delist_on": None} if coins else None
    return None


def _get(url: str) -> dict:
    with urllib.request.urlopen(urllib.request.Request(url, headers=_HEADERS), timeout=10) as r:
        return json.load(r)


def fetch_feed(kind: str, get: Callable[[str], dict] = _get) -> list[dict]:
    """Первая страница раздела: [{'code', 'title', 'released'}]. Пустой ответ — сбой, а не
    «новостей нет»: в разделе всегда десятки статей, пусто значит сменился формат."""
    data = get(f"{_CMS}/list/query?type=1&catalogId={_CATALOG[kind]}&pageNo=1&pageSize=50")
    cats = (data.get("data") or {}).get("catalogs") or []
    arts = (cats[0].get("articles") if cats else None) or []
    if not arts:
        raise RuntimeError(f"лента Binance ({kind}) пришла пустой")
    return [{"code": a["code"], "title": a["title"],
             "released": datetime.fromtimestamp(int(a["releaseDate"]) / 1000, timezone.utc)}
            for a in arts]


def _article_text(node) -> str:
    """Текст статьи из дерева {'node','text','child'} — подряд, без разметки."""
    if isinstance(node, dict):
        if node.get("node") == "text":
            return node.get("text") or ""
        return "".join(_article_text(c) for c in node.get("child") or [])
    return "".join(_article_text(c) for c in node) if isinstance(node, list) else ""


def parse_dates(text: str) -> dict[str, str | None]:
    """Сроки из текста статьи: {'futures_until': '2026-12-14 09:00', 'withdraw_until':
    '2027-02-21'}; чего нет — None. Фьючерсы Binance закрывает раньше спота, обычно на неделю.
    Дат для разных монет несколько — берём раннюю: успеть надо к ней."""
    text = re.sub(r"[\s\xa0]+", " ", html.unescape(text))
    fut = re.findall(r"Futures will close all positions and conduct an automatic settlement\b"
                     r"[^.]{0,200}? at (\d{4}-\d{2}-\d{2} \d{2}:\d{2}) ?\(UTC\)", text)
    out = re.findall(r"[Ww]ithdrawals?\b[^.]{0,160}? not be supported after "
                     r"(\d{4}-\d{2}-\d{2})", text)
    return {"futures_until": min(fut, default=None), "withdraw_until": min(out, default=None)}


def fetch_dates(code: str, get: Callable[[str], dict] = _get) -> dict[str, str | None]:
    """Сроки из статьи. Не нашли или сеть подвела — None: новость из-за этого не задерживается."""
    try:
        body = (get(f"{_CMS}/detail/query?articleCode={code}").get("data") or {}).get("body")
        return parse_dates(_article_text(json.loads(body) if isinstance(body, str) else body))
    except Exception:                                   # noqa: BLE001 — сроки не обязательны
        return parse_dates("")


def article_url(code: str) -> str:
    return f"https://www.binance.com/en/support/announcement/detail/{code}"


def is_fresh(kind: str, released: datetime, delist_on: str | None, now: datetime) -> bool:
    """Ещё новость? Делистинг — трое суток и пока дата снятия впереди, метка — двое суток."""
    if kind == "delist":
        return bool(delist_on) and str(delist_on) > now.date().isoformat() \
            and now - released <= DELIST_FRESH
    return now - released <= TAG_FRESH


def sync(now: datetime | None = None, get: Callable[[str], dict] = _get) -> list[int]:
    """Прочитать обе ленты и записать новые события. -> id тех, что надо разослать.

    Первый запуск только ставит отметку времени (runtime.exchange_events_since): всё, что вышло
    до неё, — не новость, и задним числом не рассылается."""
    now = now or clock.utcnow()
    feeds = {kind: fetch_feed(kind, get) for kind in _CATALOG}
    since = runtime.exchange_events_since()
    if since is None:
        runtime.set_value("exchange_events_since", now.isoformat())
        since = now
    fresh: list[int] = []
    for kind, arts in feeds.items():
        for a in arts:
            ev = parse_title(a["title"])
            if ev is None or ev["kind"] != kind or db.query_one(
                    "SELECT 1 AS x FROM exchange_events WHERE kind=? AND code=?",
                    (kind, a["code"])):
                continue
            new = a["released"] > since and is_fresh(kind, a["released"], ev["delist_on"], now)
            dates = fetch_dates(a["code"], get) if new and kind == "delist" else parse_dates("")
            with db.transaction() as conn:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO exchange_events(kind, code, title, coins, released_at, "
                    "delist_on, futures_until, withdraw_until, seen_at, state) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (kind, a["code"], a["title"], ",".join(ev["coins"]),
                     a["released"].isoformat(), ev["delist_on"], dates["futures_until"],
                     dates["withdraw_until"], now.isoformat(), "new" if new else "old"))
                if new and cur.rowcount == 1 and cur.lastrowid is not None:
                    fresh.append(int(cur.lastrowid))
    return fresh


def pending() -> list[dict]:
    """События, которые ещё рассылаются, — по порядку публикации."""
    return [dict(r) for r in db.query(
        "SELECT * FROM exchange_events WHERE state='new' ORDER BY released_at, id")]


def set_channel(event_id: int, state: str | None, msg_id: int | None = None) -> None:
    db.execute("UPDATE exchange_events SET channel=?, channel_msg_id=COALESCE(?, channel_msg_id) "
               "WHERE id=?", (state, msg_id, event_id))


def finish(event_id: int) -> None:
    db.execute("UPDATE exchange_events SET state='done' WHERE id=?", (event_id,))


def expired(ev: dict, now: datetime) -> bool:
    """Сутки не могли разослать — уже не новость."""
    return now - datetime.fromisoformat(ev["seen_at"]) > SEND_WINDOW


def claim_dm(event_id: int, tg_id: int) -> bool:
    """Захватить личку до отправки. -> True, если этому человеку ещё не слали."""
    with db.transaction() as conn:
        cur = conn.execute("INSERT OR IGNORE INTO exchange_event_sends(event_id, tg_id, sent_at) "
                           "VALUES (?,?,?)", (event_id, tg_id, clock.utcnow_iso()))
        return cur.rowcount == 1


def release_dm(event_id: int, tg_id: int) -> None:
    """Вернуть захваченную личку: она точно не ушла, повторим."""
    db.execute("DELETE FROM exchange_event_sends WHERE event_id=? AND tg_id=?", (event_id, tg_id))


def dm_todo(event_id: int, user_ids: list[int]) -> list[int]:
    done = {r["tg_id"] for r in db.query(
        "SELECT tg_id FROM exchange_event_sends WHERE event_id=?", (event_id,))}
    return [u for u in user_ids if u not in done]
