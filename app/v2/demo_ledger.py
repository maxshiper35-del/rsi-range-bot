"""Учёт демо-шортов после делистингов и листингов (замеры №30-Д и №36-Д, scripts/delist_demo.py).

Позиции этих замеров живут на том же демо-счёте BingX (VST), что и позиции executor, но
ведёт их отдельный скрипт со своим учётом — файлом `data/forward/delist/demo_state.json`.
Модуль намеренно крошечный и без тяжёлых импортов: его читает и скрипт замера, и такт
executor: не считать эти позиции сиротами (`bingx_executor.orphan_positions`) и не принимать их
долю в общей позиции монеты за свою (`share`).

Регистрации: docs/measurements/2026-11-29-delist-demo.md, 2026-12-25-listing-demo.md.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

# состояния, в которых на бирже может быть наша позиция
LIVE = ("entering", "open")


def root() -> Path:
    return Path(os.environ.get("DATA_ROOT", "data")) / "forward" / "delist"


def state_path() -> Path:
    return root() / "demo_state.json"


def load() -> dict:
    p = state_path()
    return json.loads(p.read_text()) if p.exists() else {}


def save(state: dict) -> None:
    """Атомарная запись: сбой посреди записи не оставит полфайла."""
    p = state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    os.replace(tmp, p)


def share(symbol: str, side: str) -> float:
    """Сколько в общей позиции символа и стороны принадлежит замерам."""
    return sum(p["qty"] for p in open_positions() if p["symbol"] == symbol and p["side"] == side)


def open_positions() -> list[dict]:
    """Позиции замера в формате учёта executor: [{symbol, side, qty}].

    Любая беда с файлом (нет, битый, чужой формат) -> []: тогда executor честно покажет
    позицию как сироту — лучше лишний алерт, чем спрятанная позиция."""
    try:
        state = load()
        out = []
        for row in state.values():
            if row.get("state") in LIVE and row.get("symbol") and float(row.get("qty") or 0) > 0:
                out.append({"symbol": row["symbol"], "side": "SHORT", "qty": float(row["qty"])})
        return out
    except Exception:                                   # noqa: BLE001 — учёт не роняет такт
        return []
