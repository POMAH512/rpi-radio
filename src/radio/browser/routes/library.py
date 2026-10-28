"""Blueprint ``library``: Библиотека (список/удаление) и экспорт подборки.

Роуты: ``GET /api/browser/library``, ``POST /api/browser/library/delete`` и
``POST /api/browser/export-zip``. Разрушающие роуты принимают только JSON и
проверяют Origin/Referer (см. :meth:`WebContext.origin_ok`).
"""

from __future__ import annotations

import datetime
import logging
import os
import shutil
import tempfile
import zipfile

from flask import Blueprint, jsonify, send_file

from ... import library_util, media_index
from ..export import (
    _EXPORT_FREE_MARGIN,
    _cleanup_stale_archives,
    _export_temp_dir,
    _ffmpeg_bin,
    _remove_file,
    _safe_zip_name,
    _transcode_to_mp3,
    _unique_zip_name,
)

logger = logging.getLogger(__name__)


def create_library_bp(ctx) -> Blueprint:
    bp = Blueprint("library", __name__)

    @bp.get("/api/browser/library")
    def api_library():
        return jsonify({"items": [ctx.song_view(n) for n in ctx.library_files()]})

    @bp.post("/api/browser/library/delete")
    def api_library_delete():
        """Удалить физические файлы Библиотеки — только JSON + ``confirm: true``.

        Разрушающий роут: form-тело не принимается, Origin/Referer обязан
        указывать на наш хост, а тело — явно подтверждать удаление.
        """
        if not ctx.origin_ok():
            return jsonify({"ok": False, "error": "Запрос с чужого Origin"}), 403
        data = ctx.json_body()
        if data is None:
            return jsonify({"ok": False, "error": "Некорректный запрос"}), 400
        if data.get("confirm") is not True:
            return jsonify({
                "ok": False,
                "error": "Удаление требует подтверждения (confirm: true)",
            }), 400
        raw = data.get("items")
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list) or not raw:
            return jsonify({"ok": False, "error": "Не выбраны треки"}), 400
        deleted = []
        for rel in raw:
            path = ctx.library_path(rel)
            if path is None:
                continue
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.warning("browser library delete: %s: %s", rel, exc)
                continue
            cover = library_util.cover_path_for(path)
            if os.path.isfile(cover):
                try:
                    os.remove(cover)
                except OSError:
                    pass
            # Каталог — единая правда «что и где»: удалённый файл не должен
            # остаться в индексе (иначе очередь и known.txt врут).
            media_index.remove(ctx.cfg, str(rel).replace(os.sep, "/"))
            deleted.append(str(rel))
        if not deleted:
            return jsonify({"ok": False, "error": "Нечего удалять"}), 400
        return jsonify({"ok": True, "deleted": len(deleted)})

    @bp.post("/api/browser/export-zip")
    def api_export_zip():
        """Собрать подборку в один ZIP и отдать файлом (окно «Сохранить как»).

        Разрушающий роут: принимает ТОЛЬКО ``application/json`` и только с
        нашего Origin/Referer (см. ``_origin_ok``). Тело:
        ``{source, folder, files:[{file,artist,title,ext}]}`` + необязательный
        ``format`` (``"mp3"`` | ``"original"``; отсутствует/невалиден ->
        ``bcfg.export_format``). Form-поле ``payload`` больше не поддерживается.
        Формат ``mp3`` (дефолт; веб-UI его не шлёт) отдаёт MP3: mp3-источники
        копируются как есть, остальные перекодируются ffmpeg в MP3 (libmp3lame,
        теги, парная обложка). Сбой/отсутствие ffmpeg -> трек пропускается, запрос
        не срывается. В архив попадают только реально существующие аудиофайлы
        источника; имена — ``Исполнитель - Название.ext`` (+ ``.m3u8``). Файлы
        РПи/битые/выходящие за корень — пропускаются.
        """
        if not ctx.origin_ok():
            return jsonify({"ok": False, "error": "Запрос с чужого Origin"}), 403
        data = ctx.json_body()
        if data is None:
            return jsonify({"ok": False, "error": "Некорректный запрос"}), 400

        root = ctx.root_for(str(data.get("source") or "disk"))
        if root is None:
            return jsonify({"ok": False, "error": "Неизвестный источник"}), 400

        files = data.get("files")
        if not isinstance(files, list) or not files:
            return jsonify({"ok": False, "error": "Список треков пуст"}), 400

        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        zip_root = _safe_zip_name(data.get("folder")) or f"podborka_{stamp}"

        # Куда класть временный архив/транскоды. НЕ /tmp: на Pi это tmpfs на
        # 256 МБ, и несжатый ZIP подборки туда не влезает (ENOSPC). См.
        # _export_temp_dir. Нужен до транскодинга (пишем .mp3 туда же).
        temp_dir = _export_temp_dir(ctx.bcfg)
        _cleanup_stale_archives(temp_dir)

        # Формат вывода: только из JSON-тела, иначе из конфига.
        # Невалидное значение -> дефолт конфига -> mp3.
        fmt = str(data.get("format") or "").strip().lower()
        if fmt not in ("mp3", "original"):
            fmt = str(getattr(ctx.bcfg, "export_format", "mp3") or "mp3").strip().lower()
        if fmt not in ("mp3", "original"):
            fmt = "mp3"

        # ffmpeg нужен только для mp3-режима и только для не-mp3 источников.
        ffmpeg = _ffmpeg_bin(ctx.bcfg) if fmt == "mp3" else None

        used: set = set()
        plan: list = []       # {src, arcname, src_ext}
        skipped = 0           # пропущенные треки (нет ffmpeg/сбой транскода)
        needed = 0            # оценка размера (исходники >= mp3 — консервативно)
        for it in files:
            if not isinstance(it, dict):
                continue
            rel = str(it.get("file") or "")
            path = library_util.resolve_in(root, rel) if rel else None
            if path is None or not os.path.isfile(path):
                continue
            src_ext = os.path.splitext(path)[1]
            # mp3-режим без ffmpeg: не-mp3 треки сразу пропускаем (без транскода).
            if fmt == "mp3" and src_ext.lower() != ".mp3" and not ffmpeg:
                skipped += 1
                continue
            out_ext = ".mp3" if fmt == "mp3" else src_ext
            artist = _safe_zip_name(it.get("artist"))
            title = _safe_zip_name(it.get("title")) or _safe_zip_name(
                os.path.splitext(os.path.basename(path))[0]
            )
            base = f"{artist} - {title}" if artist else title
            name = _unique_zip_name(
                _safe_zip_name(base + out_ext) or ("track" + out_ext), used
            )
            plan.append({
                "src": path,
                "arcname": f"{zip_root}/{name}",
                "src_ext": src_ext,
                "artist": artist,
                "title": title,
            })
            try:
                needed += os.path.getsize(path)
            except OSError:
                pass

        if not plan:
            return jsonify({"ok": False, "error": "Нет доступных файлов"}), 400

        # Pre-flight: оцениваем суммарный размер и свободное место. Лучше
        # вернуть понятный 507, чем словить ENOSPC на середине записи и отдать 500.
        try:
            free = shutil.disk_usage(temp_dir).free
        except OSError as exc:
            logger.warning("export-zip: не удалось оценить место: %s", exc)
            needed = free = None
        if needed is not None and free is not None and needed + _EXPORT_FREE_MARGIN > free:
            return jsonify({
                "ok": False,
                "error": "Подборка слишком большая для сохранения — уменьшите список треков",
            }), 507

        tmp_path = None
        tmp_mp3: set = set()   # временные .mp3 — чистим на любой ошибке
        names: list = []
        try:
            tmp = tempfile.NamedTemporaryFile(
                delete=False, suffix=".zip", dir=temp_dir
            )
            tmp_path = tmp.name
            tmp.close()
            with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_STORED) as zf:
                for item in plan:
                    disk_path = item["src"]
                    if fmt == "mp3" and item["src_ext"].lower() != ".mp3":
                        if not ffmpeg:
                            skipped += 1
                            continue
                        # Не-mp3 -> транскод во временный .mp3 в ТОМ ЖЕ каталоге;
                        # после записи в ZIP сразу удаляем (не плодим копии).
                        disk_path = _transcode_to_mp3(
                            ctx.bcfg, temp_dir, item["src"],
                            item["artist"], item["title"], ffmpeg,
                        )
                        if disk_path is None:
                            skipped += 1
                            continue
                        tmp_mp3.add(disk_path)
                    zf.write(disk_path, item["arcname"])
                    names.append(os.path.basename(item["arcname"]))
                    if disk_path in tmp_mp3:
                        _remove_file(disk_path)
                        tmp_mp3.discard(disk_path)
                if not names:
                    _remove_file(tmp_path)
                    tmp_path = None
                    return jsonify({"ok": False, "error": "Нет доступных файлов"}), 400
                m3u = "#EXTM3U\n" + "".join(n + "\n" for n in names)
                zf.writestr(f"{zip_root}/podborka_{stamp}.m3u8", m3u.encode("utf-8"))
        except OSError as exc:
            # ENOSPC и прочие ошибки ФС: чистим огрызки и отвечаем JSON, а не 500.
            if tmp_path:
                _remove_file(tmp_path)
            for p in tmp_mp3:
                _remove_file(p)
            logger.warning("export-zip: %s", exc)
            return jsonify({
                "ok": False,
                "error": "Подборка слишком большая для сохранения — уменьшите список треков",
            }), 507
        except Exception as exc:  # noqa: BLE001 — не отдаём HTML-500 наружу
            if tmp_path:
                _remove_file(tmp_path)
            for p in tmp_mp3:
                _remove_file(p)
            logger.warning("export-zip: неожиданная ошибка: %s", exc)
            return jsonify({"ok": False, "error": "Не удалось собрать архив"}), 500

        response = send_file(
            tmp_path,
            mimetype="application/zip",
            as_attachment=True,
            download_name=f"podborka_{zip_root}.zip",
        )
        response.call_on_close(lambda: _remove_file(tmp_path))
        # Диагностика: сколько треков не удалось перекодировать (тело не меняем).
        response.headers["X-Skipped-Tracks"] = str(skipped)
        return response

    return bp
