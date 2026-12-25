"""Замер №30-Д: правило №28 (шорт после объявления Binance о делистинге, стоп +30%) на
демо-счёте BingX — виртуальные деньги (VST), параллельно бумажной проверке №30.
Регистрация: docs/measurements/2026-11-29-delist-demo.md.

  export DATA_ROOT="/Users/mac/bot ctypto/data"
  .venv/bin/python -m scripts.delist_demo tick      # launchd, раз в минуту
  .venv/bin/python -m scripts.delist_demo status    # что ждёт, что открыто, что закрыто
  .venv/bin/python -m scripts.delist_demo check     # связь с демо-счётом, ордеров не ставит
  .venv/bin/python -m scripts.delist_demo selftest  # пробный круг на 10 VST (шорт, стоп, закрытие)
  .venv/bin/python -m scripts.delist_demo ping      # пробное уведомление админам в Telegram

События берутся из events.jsonl сборщика №30 (scripts/delist_forward.py) — своей ленты
у скрипта нет. По каждому событию ровно одна сделка:
  вход   — рыночный шорт в первый час, который начинается не раньше 60 минут после
           публикации (то же время, что у бумажного варианта); объём NOTIONAL_VST без плеча:
           перед ордером плечо шорта ставится 1x и перечитывается с биржи, не подтвердилось —
           не входим;
  стоп   — +30% от цены входа, отдельным ордером биржи сразу после входа;
  выход  — по рынку в 00:00 UTC даты делистинга.

БЕЗОПАСНОСТЬ. Только демо: sandbox включается в коде и проверяется по адресу API перед
каждым запуском, реальный счёт этим скриптом торговать нельзя. На том же демо-счёте живёт
executor бота, поэтому:
  * свои ордера помечены clientOrderID с префиксом rsiD, стоп снимается только по id,
    который вернула биржа при его постановке, — чужие ордера не трогаются никогда;
  * если на счёте уже есть шорт той же монеты (сделка бота), событие пропускается:
    в hedge-режиме позиции одной стороны сливаются;
  * позиции замера видны executor через app/v2/demo_ledger.py и не считаются сиротами;
  * плечо меняется только у шорта этой монеты и после сделки возвращается прежнее.
Файл DEMO_OFF в папке данных замера останавливает новые входы; открытые позиции скрипт
продолжает вести до выхода.

СТОРОЖ. Сборщик №30 — единственный источник событий. Если он не читал ленту дольше 30 минут,
такт один раз пишет об этом в Telegram и ещё раз — когда сборщик ожил. Сам такт каждую минуту
отмечает свой пульс в файле demo_heartbeat: за ним, в свою очередь, следит сборщик.

УВЕДОМЛЕНИЯ. Каждый шаг сделки (новое событие, пропуск, вход, стоп, выход, сбой) уходит админам
бота в Telegram одним сообщением в конце такта — после ордеров и записи учёта, чтобы сеть
Telegram не задерживала торговлю. Нет токена или списка админов — скрипт молча работает без них.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import time
from datetime import datetime, timezone

from app.v2 import demo_ledger as L

NOTIONAL_VST = 150.0        # объём сделки: как депозит владельца, без плеча
STOP_UP = 0.30              # стоп: +30% от цены входа (правило №28)
LEVERAGE = 1                # плечо шорта. По умолчанию на счёте изолированные 20x: с ними биржа
                            # ликвидирует уже на +5%, задолго до стопа (так закрылась HEI 08.12)
DELAY_MS = 60 * 60_000      # вход не раньше чем через 60 минут после публикации
HOUR_MS = 3_600_000
GRACE_MS = 120_000          # опоздали ко входу больше чем на 2 минуты — событие пропускается
AHEAD_MS = 75_000           # за столько до входа/выхода тик остаётся ждать точного времени
CHECK_MS = 300_000          # открытую позицию сверяем с биржей раз в 5 минут
STALE_MS = 30 * 60_000      # сборщик не читал ленту дольше — тревога (шесть пропущенных опросов)
PREFIX = "rsiD"
SELFTEST_VST = 10.0         # объём пробного круга
DONE = ("closed", "skipped", "error")


def now_ms() -> int:
    return int(time.time() * 1000)


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def t_in_ms(release_ms: int) -> int:
    """Начало первого часа не раньше чем через 60 минут после публикации (как в №28/№30)."""
    t = int(release_ms) + DELAY_MS
    return -(-t // HOUR_MS) * HOUR_MS


def t_out_ms(delist: str) -> int:
    day = datetime.strptime(delist, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return int(day.timestamp() * 1000)


def key(ev: dict) -> str:
    return f"{ev['ann']}:{ev['token']}"


def client_id(row: dict) -> str:
    return (PREFIX + re.sub(r"[^A-Za-z0-9]", "", row["ann"])[:12] + row["token"])[:40]


def read_events() -> list[dict]:
    p = L.root() / "events.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()] if p.exists() else []


_OUTBOX: list[str] = []      # строки для Telegram, копятся за такт


def _load_env() -> None:
    try:
        from dotenv import find_dotenv, load_dotenv
        load_dotenv(os.environ.get("ENV_FILE") or find_dotenv(usecwd=True))
    except ImportError:                                 # pragma: no cover
        pass


def send_telegram(text: str) -> int:
    """Сообщение админам бота прямым запросом к Bot API, без aiogram (тот же путь, что у
    scripts/youtube_token_watch.py). -> скольким доставлено. Сбой сети такт не роняет."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    ids = [x.strip() for x in os.environ.get("TELEGRAM_ADMIN_IDS", "").split(",") if x.strip()]
    if not token or not ids:
        return 0
    import urllib.parse
    import urllib.request
    ok = 0
    for uid in ids:
        data = urllib.parse.urlencode({"chat_id": uid, "text": text[:4096]}).encode()
        try:
            urllib.request.urlopen(                     # noqa: S310
                f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=10).read()
            ok += 1
        except Exception as e:                          # noqa: BLE001
            print(f"telegram: не ушло ({type(e).__name__})", flush=True)   # без текста: в нём адрес
    return ok


def flush_outbox() -> None:
    if _OUTBOX:
        text = "\n".join(_OUTBOX)
        _OUTBOX.clear()
        send_telegram("📉 Демо-шорт по делистингам (BingX, VST)\n" + text)


def _safe(text: str) -> str:
    """Текст ошибки для уведомления: без адресов запросов (в них параметры подписи)."""
    return re.sub(r"https?://\S+", "<адрес>", text)[:140]


def log(row: dict, text: str) -> None:
    line = f"{iso(now_ms())} {row.get('token', '?')}: {text}"
    print(line, flush=True)
    _OUTBOX.append(f"{row.get('token', '?')}: {text}")
    with open(L.root() / "demo_log.jsonl", "a") as f:
        f.write(json.dumps({"t": iso(now_ms()), "ann": row.get("ann"), "token": row.get("token"),
                            "state": row.get("state"), "text": text}, ensure_ascii=False) + "\n")


# ───────────────────────── биржа ─────────────────────────

def assert_sandbox(ex) -> None:
    """Все адреса API обязаны быть демо-адресами BingX. Иначе — стоп до любого запроса."""
    urls = json.dumps(ex.urls.get("api"))
    if "open-api-vst." not in urls or "open-api." in urls.replace("open-api-vst.", ""):
        raise RuntimeError("адрес API не демо (VST) — торговля этим скриптом запрещена")


def exchange():
    import ccxt
    _load_env()
    ex = ccxt.bingx({
        "apiKey": os.environ.get("BINGX_API_KEY", ""),
        "secret": os.environ.get("BINGX_API_SECRET", ""),
        "timeout": 20000,
        "options": {"defaultType": "swap"},
    })
    ex.set_sandbox_mode(True)
    assert_sandbox(ex)
    ex.load_markets()
    return ex


def bingx_symbol(ex, token: str) -> str | None:
    for base in (token, f"1000{token}"):
        s = f"{base}/USDT:USDT"
        m = ex.markets.get(s)
        if m and m.get("active", True) and m.get("swap", True):
            return s
    return None


def short_qty(ex, symbol: str) -> float:
    """Объём шорта по символу на счёте (hedge-режим). Сетевой сбой поднимается наверх:
    «не знаю» нельзя путать с «позиции нет»."""
    for p in ex.fetch_positions([symbol]):
        if (p.get("side") or "").upper() == "SHORT":
            return float(p.get("contracts") or 0.0)
    return 0.0


def short_leverage(ex, symbol: str) -> int:
    """Плечо шорта по монете, как его видит биржа (0 — не сказала)."""
    return int((ex.fetch_leverage(symbol) or {}).get("shortLeverage") or 0)


def set_short_leverage(ex, symbol: str, x: int) -> None:
    """Поставить плечо шорта и перечитать. Не подтвердилось — исключение. Лонг не трогаем."""
    ex.set_leverage(x, symbol, params={"side": "SHORT"})
    got = short_leverage(ex, symbol)
    if got != x:
        raise RuntimeError(f"плечо шорта на бирже {got}x вместо {x}x")


def drop_leverage(ex, row: dict, state: dict) -> None:
    """Перед входом: плечо шорта 1x. Прежнее пишем в учёт ДО смены, чтобы потом вернуть."""
    before = short_leverage(ex, row["symbol"])
    if before != LEVERAGE:
        row["lev_before"] = before
        L.save(state)
        set_short_leverage(ex, row["symbol"], LEVERAGE)


def give_back_leverage(get_ex, row: dict) -> None:
    """После сделки: вернуть плечо, которое было до неё, — счёт общий с executor. Перп снят —
    возвращать нечему. На счёте другой шорт монеты — не трогаем: 20x приблизило бы его
    ликвидацию. Сделка к этому моменту закрыта и записана, поэтому сбой здесь такт не роняет."""
    before = row.get("lev_before")
    if not before:
        return
    why = ""
    try:
        ex = get_ex()
        if gone(ex, row):
            return
        if short_qty(ex, row["symbol"]) > 0:
            why = "на счёте есть другой шорт этой монеты"
        else:
            set_short_leverage(ex, row["symbol"], before)
    except Exception as e:                              # noqa: BLE001
        why = type(e).__name__
    if why:
        log(row, f"плечо шорта осталось {LEVERAGE}x, было {before}x: {why}")


def _filled(ex, o: dict, symbol: str) -> dict:
    """Ответ create_order может прийти без цены исполнения — дочитать по id."""
    o = o or {}
    if not o.get("average") and o.get("id"):
        try:
            o = ex.fetch_order(o["id"], symbol) or o
        except Exception:                               # noqa: BLE001
            pass
    return o


def _fee(o: dict) -> float:
    try:
        return abs(float(((o or {}).get("fee") or {}).get("cost") or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _status(ex, oid: str | None, symbol: str) -> tuple[str | None, dict]:
    """Статус своего ордера: open / closed / canceled / None (биржа не ответила)."""
    if not oid:
        return None, {}
    try:
        o = ex.fetch_order(oid, symbol) or {}
    except Exception as e:                              # noqa: BLE001
        if "not exist" in str(e).lower() or "80016" in str(e):
            return "canceled", {}
        return None, {}
    return (o.get("status") or "").lower() or None, o


def _cancel_own(ex, oid: str | None, symbol: str) -> None:
    """Снять СВОЙ ордер по id. Уже исполнен или снят — не ошибка. Других не трогает."""
    if not oid:
        return
    try:
        ex.cancel_order(oid, symbol)
    except Exception as e:                              # noqa: BLE001
        if "not exist" not in str(e).lower() and "80016" not in str(e):
            raise


def _place_stop(ex, row: dict) -> str | None:
    o = ex.create_order(row["symbol"], "market", "buy", float(row["qty"]), None,
                        params={"stopLossPrice": float(row["stop_px"]),
                                "hedged": True, "reduceOnly": True})
    return (o or {}).get("id")


def _close_market(ex, row: dict) -> dict:
    """Закрыть свою часть шорта по рынку: не больше своего объёма и не больше позиции."""
    qty = min(float(row["qty"]), short_qty(ex, row["symbol"]))
    if qty <= 0:
        return {}
    o = ex.create_order(row["symbol"], "market", "buy", qty, None,
                        params={"hedged": True, "reduceOnly": True})
    return _filled(ex, o, row["symbol"])


def _exit_from_trades(ex, row: dict) -> tuple[float | None, float]:
    """Цена и комиссия выхода из своих сделок (покупки по шорту после входа).

    Нужна, когда ордер цену не несёт: сработавший стоп BingX закрывается со status=closed,
    но без average — исполнение живёт в отдельном рыночном ордере (смоук executor 02.09).
    since обязателен: без него BingX отдаёт не последние сделки (замер 24.10)."""
    try:
        since = int(row.get("entry_ts") or row["t_in"]) - 60_000
        buys = [t for t in ex.fetch_my_trades(row["symbol"], since=since, limit=100) or []
                if t.get("side") == "buy" and (t.get("timestamp") or 0) >= since
                and ((t.get("info") or {}).get("positionSide") or "SHORT").upper() == "SHORT"]
        if not buys:
            return None, 0.0
        last = max(buys, key=lambda t: t.get("timestamp") or 0)
        return float(last["price"]), _fee(last)
    except Exception:                                   # noqa: BLE001
        return None, 0.0


def _funding(ex, row: dict) -> float | None:
    """Фандинг за время сделки в VST (плюс — получили). Не удалось узнать — None."""
    try:
        since = int(row.get("entry_ts") or row["t_in"])
        rows = ex.fetch_funding_history(row["symbol"], since=since, limit=200) or []
        return sum(float(r.get("amount") or 0.0) for r in rows
                   if since <= (r.get("timestamp") or 0) <= now_ms())
    except Exception:                                   # noqa: BLE001
        return None


# ───────────────────────── шаги сделки ─────────────────────────

def market_id(symbol: str) -> str:
    """Имя рынка на самой бирже: MOVR/USDT:USDT -> MOVR-USDT."""
    return symbol.split(":")[0].replace("/", "-")


def _raw_exit(ex, row: dict) -> tuple[float | None, float, int | None]:
    """Закрывающие сделки по рынку, которого ccxt уже не знает: BingX снял перп, но историю
    сделок по сырому имени отдаёт. -> (средняя цена выхода, комиссия, время). Сбой запроса
    поднимается наверх: такт повторит, а не запишет сделку без цены."""
    since = int(row.get("entry_ts") or row["t_in"]) - 60_000
    res = ex.swapV2PrivateGetTradeAllFillOrders({
        "symbol": market_id(row["symbol"]), "startTs": since, "endTs": now_ms(),
        "tradingUnit": "COIN"})
    fills = [f for f in ((res.get("data") or {}).get("fill_orders") or [])
             if f.get("side") == "BUY" and f.get("positionSide") == "SHORT"]
    vol = sum(float(f.get("volume") or 0.0) for f in fills)
    if vol <= 0:
        return None, 0.0, None
    px = sum(float(f["price"]) * float(f["volume"]) for f in fills) / vol
    fee = sum(abs(float(f.get("commission") or 0.0)) for f in fills)
    try:
        last = max(f["filledTm"] for f in fills).replace("Z", "+00:00")
        ts = int(datetime.fromisoformat(last).timestamp() * 1000)
    except (KeyError, ValueError, TypeError):
        ts = None
    return px, fee, ts


def closed_by(ex, row: dict, default: str) -> str:
    """Кто закрыл позицию, если не скрипт. Ликвидация видна только в истории дохода
    (INSURANCE_CLEAR): у HEI 08.12 закрывающий ордер выглядел обычным лимитным, а список
    принудительных ордеров (forceOrders) демо-биржа отдала пустым."""
    try:
        res = ex.swapV2PrivateGetUserIncome({
            "symbol": market_id(row["symbol"]), "incomeType": "INSURANCE_CLEAR",
            "startTime": int(row.get("entry_ts") or row["t_in"]), "endTime": now_ms(),
            "limit": 100})
        return "ликвидация" if res.get("data") else default
    except Exception:                                   # noqa: BLE001 — итог важнее подписи
        return f"{default}; причину биржа не отдала"


def settle_delisted(ex, row: dict) -> None:
    """Перп снят с BingX раньше нашего выхода (MOVR 14.12 — через 6 суток после входа): биржа
    сама закрыла позицию и сняла стоп. Ордеров не шлём — записываем итог."""
    px, fee, ts = _raw_exit(ex, row)
    finalize(ex, row, px, fee, closed_by(ex, row, "перп снят с BingX"), exit_ts=ts)


def gone(ex, row: dict) -> bool:
    return row["symbol"] not in ex.markets


def finalize(ex, row: dict, exit_px: float | None, exit_fee: float, how: str,
             exit_ts: int | None = None) -> None:
    if exit_px is None:
        exit_px, fee_tr = _exit_from_trades(ex, row)
        exit_fee = exit_fee or fee_tr
    entry = float(row["entry_px"])
    notional = entry * float(row["qty"])
    fees = float(row.get("entry_fee") or 0.0) + exit_fee
    funding = _funding(ex, row)
    if exit_px is None and how == "стоп":
        exit_px, row["exit_px_assumed"] = float(row["stop_px"]), True   # биржа цену не отдала
    row.update(state="closed", how=how, exit_px=exit_px, exit_ts=exit_ts or now_ms(),
               fees_vst=fees, funding_vst=funding)
    row.pop("last_error", None)
    if exit_px is not None:
        gross = (entry - float(exit_px)) / entry
        row["gross"] = gross
        row["net"] = gross + ((funding or 0.0) - fees) / notional
    log(row, f"закрыта ({how}): вход {entry:g}, выход {exit_px}, "
             f"итог {row.get('net', float('nan')):+.2%}")


def enter(ex, row: dict, state: dict) -> None:
    sym = bingx_symbol(ex, row["token"])
    if not sym:
        row.update(state="skipped", note="на BingX нет перпа этой монеты")
        return log(row, row["note"])
    if short_qty(ex, sym) > 0:
        row.update(state="skipped", note="на счёте уже есть шорт этой монеты (сделка бота)")
        return log(row, row["note"])
    px = float(ex.fetch_ticker(sym)["last"])
    qty = float(ex.amount_to_precision(sym, NOTIONAL_VST / px))
    lim = (ex.market(sym).get("limits") or {})
    min_amt = float(((lim.get("amount") or {}).get("min")) or 0.0)
    min_cost = float(((lim.get("cost") or {}).get("min")) or 0.0)
    if qty <= 0 or qty < min_amt or qty * px < min_cost:
        row.update(state="skipped", note="объём ниже минимума биржи")
        return log(row, row["note"])
    row["symbol"] = sym
    drop_leverage(ex, row, state)                       # не вышло — исключение, ордера не будет
    # учёт ДО ордера: сбой после отправки не оставит позицию без хозяина
    row.update(state="entering", symbol=sym, qty=qty, client_id=client_id(row))
    L.save(state)
    try:
        o = ex.create_order(sym, "market", "sell", qty, None,
                            params={"positionSide": "SHORT", "clientOrderID": row["client_id"]})
    except Exception as e:                              # noqa: BLE001
        if short_qty(ex, sym) < qty * 0.98:             # позиции нет — вход не состоялся
            row.update(state="error", note=f"вход не прошёл: {str(e)[:120]}")
            return log(row, row["note"])
        o = {}                                          # ответ потерян, но позиция открыта
    o = _filled(ex, o, sym)
    row.update(entry_px=float(o.get("average") or o.get("price") or px), entry_fee=_fee(o),
               entry_id=o.get("id"), entry_ts=int(o.get("timestamp") or now_ms()))
    protect(ex, row)


def protect(ex, row: dict) -> None:
    """Поставить стоп +30%. Без стопа позицию не держим: не встал — закрываем сразу."""
    row["stop_px"] = float(ex.price_to_precision(row["symbol"], row["entry_px"] * (1 + STOP_UP)))
    try:
        row.update(state="open", stop_id=_place_stop(ex, row), checked=now_ms())
        log(row, f"шорт {row['qty']:g} {row['symbol']} по {row['entry_px']:g}, "
                 f"стоп {row['stop_px']:g}, выход {iso(row['t_out'])} UTC")
    except Exception as e:                              # noqa: BLE001
        o = _close_market(ex, row)
        row.update(state="error", exit_px=o.get("average"),
                   note=f"стоп не встал, позиция закрыта: {str(e)[:120]}")
        log(row, row["note"])


def recover_entering(ex, row: dict) -> None:
    """Тик оборвался между записью учёта и ответом биржи: открыта ли позиция на самом деле?"""
    if gone(ex, row):
        return settle_delisted(ex, row)
    if short_qty(ex, row["symbol"]) >= float(row["qty"]) * 0.98:
        pos = next((p for p in ex.fetch_positions([row["symbol"]])
                    if (p.get("side") or "").upper() == "SHORT"), {})
        row.update(entry_px=float(pos.get("entryPrice") or 0.0) or row.get("entry_px"),
                   entry_fee=row.get("entry_fee") or 0.0, entry_ts=row.get("entry_ts") or now_ms())
        protect(ex, row)
    elif now_ms() > row["t_in"] + GRACE_MS:
        row.update(state="error", note="вход не подтверждён биржей")
        log(row, row["note"])


def check_open(ex, row: dict) -> None:
    if gone(ex, row):
        return settle_delisted(ex, row)
    status, stop = _status(ex, row.get("stop_id"), row["symbol"])
    pos = short_qty(ex, row["symbol"])
    if status == "closed":
        finalize(ex, row, stop.get("average"), _fee(stop), "стоп")
    elif pos < float(row["qty"]) * 0.02:
        if status == "open":
            _cancel_own(ex, row["stop_id"], row["symbol"])
        finalize(ex, row, None, 0.0, closed_by(ex, row, "закрыта вне скрипта"))
    elif status in ("canceled", "cancelled", "expired", "rejected"):
        row["stop_id"] = _place_stop(ex, row)           # стоп сняли извне — вернуть
        log(row, "стоп был снят вне скрипта — поставлен заново")
    row["checked"] = now_ms()


def exit_by_time(ex, row: dict) -> None:
    if gone(ex, row):
        return settle_delisted(ex, row)
    status, stop = _status(ex, row.get("stop_id"), row["symbol"])
    if status == "closed":
        return finalize(ex, row, stop.get("average"), _fee(stop), "стоп")
    _cancel_own(ex, row.get("stop_id"), row["symbol"])
    o = _close_market(ex, row)
    if o:
        finalize(ex, row, o.get("average"), _fee(o), "время")
    else:
        finalize(ex, row, None, 0.0, closed_by(ex, row, "закрыта вне скрипта"))


# ───────────────────────── сторож ─────────────────────────

def collector_age_ms() -> int | None:
    """Сколько прошло с последнего удачного чтения ленты сборщиком №30. None — не читал ни разу."""
    try:
        last = json.loads((L.root() / "poll_state.json").read_text())["last_ok"]
        return now_ms() - int(datetime.fromisoformat(last).timestamp() * 1000)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def watch_collector() -> None:
    """Тревога один раз, когда сборщик замолчал, и одно сообщение, когда ожил. Флаг — файл
    COLLECTOR_STALE: без него сообщение повторялось бы каждую минуту."""
    flag = L.root() / "COLLECTOR_STALE"
    age = collector_age_ms()
    stale = age is None or age > STALE_MS
    if stale and not flag.exists():
        flag.write_text(iso(now_ms()))
        how = "ни разу" if age is None else f"уже {age // 60_000} мин"
        _OUTBOX.append(f"⚠️ Сборщик объявлений Binance не читал ленту {how}. Новые делистинги "
                       f"не увидим ни на бумаге, ни на демо. Смотреть logs/delist_forward.log и "
                       f"launchctl print gui/$(id -u)/com.rsirange.delist-forward")
    elif not stale and flag.exists():
        flag.unlink()
        _OUTBOX.append("✅ Сборщик объявлений Binance снова читает ленту.")


# ───────────────────────── такт ─────────────────────────

def _wait_until(target_ms: int, sleep) -> None:
    while (left := target_ms - now_ms()) > 0:
        sleep(min(1.0, left / 1000))


def register(state: dict, events: list[dict], now: int) -> bool:
    """Завести новые события. Опоздавшие и неторгуемые сразу помечаются пропущенными."""
    changed = False
    for ev in events:
        k = key(ev)
        if k in state:
            continue
        row = {"ann": ev["ann"], "token": ev["token"], "delist": ev["delist"],
               "release": int(ev["release"]), "t_in": t_in_ms(ev["release"]),
               "t_out": t_out_ms(ev["delist"]), "state": "pending", "seen": now}
        if not ev.get("sym"):
            row.update(state="skipped", note="на Binance нет перпа — не событие правила")
        elif now > row["t_in"] + GRACE_MS:
            row.update(state="skipped", note="событие увидено после времени входа")
        elif row["t_out"] <= row["t_in"]:
            row.update(state="skipped", note="делистинг раньше времени входа")
        state[k] = row
        changed = True
        log(row, "новое событие: вход " + iso(row["t_in"]) + " UTC"
            if row["state"] == "pending" else "пропуск: " + row["note"])
    return changed


def tick(ex_factory=None, sleep=time.sleep) -> dict:
    L.root().mkdir(parents=True, exist_ok=True)
    lock = open(L.root() / ".demo.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return {}
    _load_env()
    try:
        (L.root() / "demo_heartbeat").write_text(str(now_ms()))     # пульс: за ним следит сборщик
        watch_collector()
        return _tick(ex_factory, sleep)
    finally:
        flush_outbox()                                  # после ордеров и записи учёта


def _tick(ex_factory, sleep) -> dict:
    state = L.load()
    if register(state, read_events(), now_ms()):
        L.save(state)
    off = (L.root() / "DEMO_OFF").exists()
    ex = None

    def get_ex():
        nonlocal ex
        ex = ex or (ex_factory or exchange)()
        return ex

    for row in state.values():
        if row["state"] in DONE or row.get("selftest"):
            continue
        try:
            if row["state"] == "pending":
                if row["t_in"] - now_ms() > AHEAD_MS:
                    continue
                if off:
                    if now_ms() > row["t_in"]:
                        row.update(state="skipped", note="входы остановлены файлом DEMO_OFF")
                        log(row, row["note"])
                    continue
                _wait_until(row["t_in"], sleep)
                if now_ms() > row["t_in"] + GRACE_MS:
                    row.update(state="skipped", note="опоздали ко входу")
                    log(row, row["note"])
                else:
                    enter(get_ex(), row, state)
            elif row["state"] == "entering":
                recover_entering(get_ex(), row)
            elif row["t_out"] - now_ms() <= AHEAD_MS:
                _wait_until(row["t_out"], sleep)
                exit_by_time(get_ex(), row)
            elif now_ms() - int(row.get("checked") or 0) >= CHECK_MS:
                check_open(get_ex(), row)
        except Exception as e:                          # noqa: BLE001 — одна сделка не роняет остальные
            row["last_error"] = f"{iso(now_ms())} {type(e).__name__}: {str(e)[:160]}"
            print(f"{row.get('token')}: сбой шага — {row['last_error']}", flush=True)
            if row.get("error_kind") != type(e).__name__:       # в Telegram — только первый раз
                _OUTBOX.append(f"{row.get('token')}: сбой шага ({row['state']}) — "
                               f"{type(e).__name__}: {_safe(str(e))}. Повторю на следующем такте.")
            row["error_kind"] = type(e).__name__
        else:
            row.pop("error_kind", None)
        L.save(state)
        if row["state"] in DONE and row.get("lev_before"):
            give_back_leverage(get_ex, row)
    return state


# ───────────────────────── команды ─────────────────────────

def cmd_status(_a) -> None:
    state = L.load()
    if not state:
        print("событий пока не было")
        return
    for row in sorted(state.values(), key=lambda r: r["t_in"]):
        line = (f"{row['token']:8s} {row['state']:9s} вход {iso(row['t_in'])} "
                f"выход {iso(row['t_out'])}")
        if row.get("entry_px"):
            line += f" | вошли {row['entry_px']:g} × {row.get('qty', 0):g}"
        if row["state"] == "closed":
            line += (f" | {row.get('how')}: {row.get('exit_px')} "
                     f"| итог {row.get('net', float('nan')):+.2%}")
        if row.get("note"):
            line += f" | {row['note']}"
        if row.get("last_error"):
            line += f" | сбой: {row['last_error']}"
        print(line)
    done = [r["net"] for r in state.values() if r["state"] == "closed" and r.get("net") is not None]
    if done:
        print(f"закрыто сделок: {len(done)}, средний итог {sum(done) / len(done):+.2%}")


def cmd_check(_a) -> None:
    """Связь с демо-счётом: баланс и позиции. Ордеров не ставит и не снимает."""
    ex = exchange()
    bal = ex.fetch_balance()
    vst = float((bal.get("total") or {}).get("VST", 0.0))
    shorts = [p for p in ex.fetch_positions() if float(p.get("contracts") or 0) > 0]
    print(f"демо-счёт BingX доступен: баланс {vst:,.0f} VST, открытых позиций {len(shorts)}, "
          f"контрактов на бирже {sum(1 for m in ex.markets.values() if m.get('swap'))}")
    print("входы остановлены (DEMO_OFF)" if (L.root() / "DEMO_OFF").exists() else "входы разрешены")


def selftest(ex, symbol: str, notional: float = SELFTEST_VST) -> dict:
    """Пробный круг теми же вызовами, что и боевой путь: плечо 1x → шорт → стоп +30% → снять свой
    стоп → закрыть → вернуть плечо. Работает только со своими id; что бы ни случилось, закрывает
    открытое собой. На время круга держит замок такта и пишет позицию в учёт, чтобы executor не
    принял её за сироту."""
    lock = open(L.root() / ".demo.lock", "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    if symbol not in ex.markets:
        raise SystemExit(f"на BingX нет {symbol}")
    if short_qty(ex, symbol) > 0:
        raise SystemExit(f"на счёте уже есть шорт {symbol} — возьмите другую монету")
    px = float(ex.fetch_ticker(symbol)["last"])
    qty = float(ex.amount_to_precision(symbol, notional / px))
    row = {"selftest": True, "ann": "selftest", "token": "SELFTEST", "symbol": symbol, "qty": qty,
           "t_in": now_ms(), "t_out": now_ms(), "state": "entering",
           "client_id": f"{PREFIX}selftest{now_ms() % 10**8}"}
    state = L.load()
    state["selftest"] = row
    L.save(state)
    out: dict = {"symbol": symbol, "qty": qty}
    try:
        out["плечо до пробы"] = short_leverage(ex, symbol)
        drop_leverage(ex, row, state)
        out["плечо при входе"] = short_leverage(ex, symbol)
        o = _filled(ex, ex.create_order(symbol, "market", "sell", qty, None, params={
            "positionSide": "SHORT", "clientOrderID": row["client_id"]}), symbol)
        row.update(entry_px=float(o.get("average") or px), entry_fee=_fee(o),
                   entry_ts=int(o.get("timestamp") or now_ms()))
        out["вход"] = row["entry_px"]
        row["stop_px"] = float(ex.price_to_precision(symbol, row["entry_px"] * (1 + STOP_UP)))
        row["stop_id"] = _place_stop(ex, row)
        out["стоп"] = row["stop_px"]
        out["статус стопа"] = _status(ex, row["stop_id"], symbol)[0]
        out["позиция видна"] = short_qty(ex, symbol) >= qty * 0.98
        # цену ликвидации ccxt не передаёт — берём из сырого ответа; она обязана быть выше стопа
        out["ликвидация по бирже"] = next(((p.get("info") or {}).get("liquidationPrice")
                                           for p in ex.fetch_positions([symbol])
                                           if (p.get("side") or "").upper() == "SHORT"), None)
    finally:
        if row.get("stop_id"):
            _cancel_own(ex, row["stop_id"], symbol)
            out["стоп после снятия"] = _status(ex, row["stop_id"], symbol)[0]
        closed = _close_market(ex, row)
        out["выход"] = closed.get("average")
        out["осталось шорта"] = short_qty(ex, symbol)
        give_back_leverage(lambda: ex, row)
        out["плечо после пробы"] = short_leverage(ex, symbol)
        state = L.load()
        state.pop("selftest", None)
        L.save(state)
    return out


def cmd_ping(_a) -> None:
    _load_env()
    n = send_telegram("🔔 Демо-шорт по делистингам: уведомления подключены.\n"
                      "Сюда придут новое событие, вход, стоп и выход каждой сделки на демо BingX.")
    print(f"доставлено админам: {n}")


def cmd_selftest(a) -> None:
    for k, v in selftest(exchange(), a.symbol).items():
        print(f"{k}: {v}")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("tick", "status", "check", "ping"):
        sub.add_parser(name)
    st = sub.add_parser("selftest")
    st.add_argument("--symbol", default="DOGE/USDT:USDT")
    a = ap.parse_args()
    {"tick": lambda _a: tick(), "status": cmd_status, "check": cmd_check, "ping": cmd_ping,
     "selftest": cmd_selftest}[a.cmd](a)


if __name__ == "__main__":
    main()
