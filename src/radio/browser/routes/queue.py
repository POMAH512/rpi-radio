"""Blueprint ``queue``: очередь сессии и управление воспроизведением.

Роуты: ``GET /api/browser/queue``, ``POST /api/browser/play|advance|remove``.
Все stateful - читают ``X-Client-Id`` (пусто → ``public``).
"""

from __future__ import annotations

import os

from flask import Blueprint, jsonify, request

from ... import stations as stations_mod, titles
from .. import state
from ..fetcher import reconcile_queue


def create_queue_bp(ctx) -> Blueprint:
    bp = Blueprint("queue", __name__)

    @bp.get("/api/browser/queue")
    def api_queue():
        # Read-only: чужой sid не должен создавать файл сессии (см. _sid).
        sid = ctx.sid(touch=False)
        # Очередь сверяем с диском: удалённый напрямую на шаре трек иначе
        # остаётся «текущим», клиент получает ``source: null`` и play молчит
        # (см. ``fetcher.prune_missing``).
        queue = reconcile_queue(ctx.cfg, ctx.bcfg, sid)
        # «Что играет сейчас» - в историю прослушиваний (антиповтор волны).
        # Пишем только при смене головы очереди: опрос идёт каждые несколько
        # секунд и без этого переписывал бы файл сессии в простое.
        state.note_head(ctx.cfg, sid)
        items = []
        for name in queue:
            view = ctx.song_view(name)
            if view.get("source") is None:
                # Файл есть, но не резолвится (неподдерживаемый формат и т.п.) -
                # неиграемый пункт не отдаём.
                continue
            view["removable"] = bool(items)
            items.append(view)
        # Хвост - только ЕЩЁ НЕ забранные пункты волны (от курсора), как на 8081.
        # Если показывать весь манифест, уже проигранные/забранные пункты всплывают
        # в хвосте заново - список выглядит полным, хотя очередь пуста.
        local_norms = [titles.normalize_title(ctx.basename(it["id"])) for it in items]
        library_names = ctx.library_files()
        # Дисковая волна (sig ``local:``) целиком собрана из Библиотеки - её хвост
        # по определению «с диска» (в т.ч. mp3/flac, которые ``library_match_one``,
        # зеркалящий серверный ogg-контракт, не видит). Серверная волна - как раньше.
        local_wave = state.wave(ctx.cfg, sid)[0].startswith("local:")
        for i, title in enumerate(state.remaining(ctx.cfg, sid)):
            want = titles.normalize_title(title)
            if not want:
                continue
            if any(want == ln or want in ln or ln in want for ln in local_norms if ln):
                continue
            items.append({
                "id": f"wave:{i}",
                "title": titles.clean_display(title),
                "subtitle": "",
                "duration": 0,
                "state": "wave",
                # Откуда приедет пункт: совпал с Библиотекой → «с диска»,
                # иначе его скачает сервер → «с сервера».
                "source": (
                    "disk"
                    if local_wave or titles.library_match_one(title, library_names)
                    else "server"
                ),
                # Волновой хвост пассивен: без этого клиент рисовал бы
                # свайп-подложку «Убрать» (и она просвечивала через opacity волны).
                "removable": False,
            })
        # Пока играет локальная (диск) волна - «Загружаю волну…» не показываем:
        # пользователь уже слышит музыку, а серверный pending истечёт по TTL.
        pending = state.is_pending(ctx.cfg, sid) and not local_wave
        fallback = None
        if not state.get_queue(ctx.cfg, sid) and ctx.bcfg.fallback_enabled:
            fallback = ctx.fallback_view(ctx.bcfg.fallback_station)
        last_ok, last_fb = state.get_download_health(ctx.cfg, sid)
        if last_ok is not None and (last_fb is None or last_ok >= last_fb):
            health = "ok"
        elif last_fb is not None:
            health = "down"
        else:
            health = "unknown"
        return jsonify({
            "items": items,
            "pending": pending,
            "fallback": fallback,
            "download": {
                "state": health,
                "last_server_ok": last_ok,
                "last_fallback": last_fb,
            },
        })

    @bp.post("/api/browser/play")
    def api_play():
        sid = ctx.sid()
        data = request.get_json(silent=True) or request.form.to_dict()
        source = data.get("source")
        if source == "orders":
            queue = state.get_queue(ctx.cfg, sid)
            if not queue:
                return jsonify({"ok": False, "error": "Список пуст"}), 400
            index = max(0, min(int(data.get("index") or 0), len(queue) - 1))
            name = queue[index]
            state.move_to_front(ctx.cfg, name, sid)
            state.note_played(ctx.cfg, name, sid)
            state.set_seed(ctx.cfg, os.path.splitext(os.path.basename(name))[0], sid)
            return jsonify({"ok": True, "item": ctx.song_view(name)})
        if source == "library":
            files = ctx.library_files()
            if not files:
                return jsonify({"ok": False, "error": "Библиотека пуста"}), 400
            index = max(0, min(int(data.get("index") or 0), len(files) - 1))
            name = files[index]
            state.move_to_front(ctx.cfg, name, sid)
            state.note_played(ctx.cfg, name, sid)
            state.set_seed(ctx.cfg, os.path.splitext(os.path.basename(name))[0], sid)
            return jsonify({"ok": True, "item": ctx.song_view(name)})
        if source == "radio":
            st = stations_mod.by_id(str(data.get("station_id", "")))
            if st is None:
                return jsonify({"ok": False, "error": "Неизвестная станция"}), 400
            return jsonify({"ok": True, "item": None, "url": st.url})
        return jsonify({"ok": False, "error": "Не указан источник"}), 400

    @bp.post("/api/browser/advance")
    def api_advance():
        sid = ctx.sid()
        data = request.get_json(silent=True) or request.form.to_dict()
        name = str(data.get("id", "")).strip()
        if name:
            # Трек дослушан - в историю антиповтора (до удаления из очереди).
            state.note_played(ctx.cfg, name, sid)
            state.remove_items(ctx.cfg, [name], sid)
        queue = state.get_queue(ctx.cfg, sid)
        return jsonify({"ok": True, "item": ctx.song_view(queue[0]) if queue else None})

    @bp.post("/api/browser/remove")
    def api_remove():
        sid = ctx.sid()
        data = request.get_json(silent=True) or request.form.to_dict()
        raw = data.get("items")
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list) or not raw:
            return jsonify({"ok": False, "error": "Не выбраны треки"}), 400
        # Серверный guard: первый пункт очереди - играющий/следующий (а при
        # длине 1 - единственный/последний) трек. По свайпу его убирать нельзя,
        # иначе очередь/волна теряют «текущий». Отбрасываем его из запроса; если
        # ничего не осталось - 400 и НЕ трогаем состояние (трек-энд идёт через
        # отдельный api_advance, там снятие переднего легально).
        requested = [str(x) for x in raw]
        queue = state.get_queue(ctx.cfg, sid)
        if queue:
            requested = [x for x in requested if x != queue[0]]
        if not requested:
            return jsonify({
                "ok": False,
                "error": "нельзя убрать играющий/первый трек",
            }), 400
        removed = state.remove_items(ctx.cfg, requested, sid)
        if removed == 0:
            return jsonify({"ok": False, "error": "Нечего убирать"}), 400
        return jsonify({"ok": True, "removed": removed})

    return bp
