"""Живой прогон 4 браузерных пользователей (8082) против реального сервера.

Запускается НА Pi. Гоняет 4 сессии с разными жанрами, каждая каждые ~3 с жмёт
«перемотку» (advance), пока локальный буфер > 1. Цель — по 3 волны на юзера.
Метрики читаются из state-файлов (sig/cursor/stall/pending), события — по HTTP.

Вывод: /tmp/radio_sim_live.json
"""

from __future__ import annotations

import json
import os
import time
import urllib.request

BASE = "http://127.0.0.1:8082"
SESS_DIR = "/home/pi/radio/data/browser_sessions"

USERS = [
    {"sid": "sim-rock", "seed": "Кино - Группа крови", "genre": "рок"},
    {"sid": "sim-pop", "seed": "Руки Вверх! - 18 мне уже", "genre": "поп 2000-х"},
    {"sid": "sim-disco", "seed": "Ottawan - Hands Up", "genre": "диско"},
    {"sid": "sim-retro", "seed": "Алла Пугачёва - Миллион алых роз", "genre": "ретро"},
]

SKIP_EVERY = 3.0
SAMPLE_EVERY = 2.0
TARGET_WAVES = 3
TMAX = 2400.0


def _http(method: str, path: str, sid: str, body: dict | None = None):
    data = None
    headers = {"X-Client-Id": sid}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))

def sess(sid: str) -> dict:
    try:
        with open(os.path.join(SESS_DIR, sid + ".json"), "r", encoding="utf-8") as fh:
            d = json.load(fh)
            return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def main() -> None:
    t0 = time.time()
    cl = {u["sid"]: {"waves": set(), "last_skip": -1e9, "skips": 0, "one_since": None,
                     "max_one": 0.0, "episodes": [], "hungry": 0.0, "hungry_since": None,
                     "pending_secs": 0.0, "samples": 0}
          for u in USERS}

    for u in USERS:
        try:
            r = _http("POST", "/api/browser/order", u["sid"], {"query": u["seed"]})
            print(f"[order] {u['sid']:10s} {u['seed']!r} -> {r}")
        except Exception as exc:  # noqa: BLE001
            print(f"[order] {u['sid']} FAILED: {exc}")

    last_sample = -1e9
    while True:
        now = time.time()
        elapsed = now - t0
        if elapsed > TMAX:
            break
        for u in USERS:
            sid = u["sid"]
            c = cl[sid]
            d = sess(sid)
            queue = [str(x) for x in (d.get("queue") or []) if str(x)]
            sig = str(d.get("sig") or "")
            titles = [str(x) for x in (d.get("titles") or [])]
            cursor = int(d.get("cursor") or 0)
            remain = len(titles[cursor:])
            pending = bool(d.get("pending")) and (d.get("until") is None or float(d.get("until") or 0) > now)
            # detect wave
            if sig and sig not in c["waves"]:
                c["waves"].add(sig)
                print(f"[wave] {sid:10s} #{len(c['waves'])} t={elapsed:6.1f} titles={titles[:3]}")
            n = len(queue)
            # skip every SKIP_EVERY while >1
            if n >= 2 and now - c["last_skip"] >= SKIP_EVERY:
                try:
                    _http("POST", "/api/browser/advance", sid, {"id": queue[0]})
                    c["skips"] += 1
                except Exception as exc:  # noqa: BLE001
                    print(f"[advance] {sid} err: {exc}")
                c["last_skip"] = now
            if n <= 1:
                if c["one_since"] is None:
                    c["one_since"] = now
            elif c["one_since"] is not None:
                dur = now - c["one_since"]
                c["episodes"].append(dur)
                c["max_one"] = max(c["max_one"], dur)
                c["one_since"] = None
            hungry = (n <= 1 and remain == 0 and not pending)
            if hungry:
                if c["hungry_since"] is None:
                    c["hungry_since"] = now
            elif c["hungry_since"] is not None:
                c["hungry"] += now - c["hungry_since"]
                c["hungry_since"] = None
            c["samples"] += 1
        if all(len(cl[u["sid"]]["waves"]) >= TARGET_WAVES for u in USERS):
            break
        time.sleep(1.0)
        last_sample = time.time()

    now = time.time()
    elapsed = now - t0
    for u in USERS:
        c = cl[u["sid"]]
        if c["one_since"] is not None:
            c["episodes"].append(now - c["one_since"])
            c["max_one"] = max(c["max_one"], now - c["one_since"])
        if c["hungry_since"] is not None:
            c["hungry"] += now - c["hungry_since"]
            c["hungry_since"] = None

    report = {
        "base": BASE,
        "elapsed_sec": round(elapsed, 1),
        "users": {u["sid"]: {
            "genre": u["genre"],
            "waves_seen": len(cl[u["sid"]]["waves"]),
            "skips": cl[u["sid"]]["skips"],
            "max_single_episode_sec": round(cl[u["sid"]]["max_one"], 1),
            "episodes_over_30s": sorted([round(e, 1) for e in cl[u["sid"]]["episodes"] if e >= 30],
                                        reverse=True)[:8],
            "hungry_seconds": round(cl[u["sid"]]["hungry"], 1),
            "final": sess(u["sid"]),
        } for u in USERS},
    }
    with open("/tmp/radio_sim_live.json", "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
