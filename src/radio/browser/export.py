"""Экспорт подборки: имена в ZIP, временный каталог и MP3-транскодинг.

Вынесено из ``webapp`` (SRP): Flask-роуты остаются в ``webapp``, а вся
файлово-ffmpeg-механика экспорта живёт здесь.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
import time

from .. import library_util

logger = logging.getLogger(__name__)

_UNSAFE_ZIP_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def _safe_zip_name(name, limit: int = 100) -> str:
    """Санитайз имени внутри ZIP: без недопустимых/управляющих символов."""
    cleaned = _UNSAFE_ZIP_NAME.sub("", str(name or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip().rstrip(". ")
    if len(cleaned) > limit:
        cleaned = cleaned[:limit].strip().rstrip(". ")
    return cleaned


def _unique_zip_name(name: str, used: set) -> str:
    """Уникальное имя в архиве: ``Имя (2).ext`` при коллизии."""
    if name not in used:
        used.add(name)
        return name
    base, ext = os.path.splitext(name)
    n = 2
    while f"{base} ({n}){ext}" in used:
        n += 1
    candidate = f"{base} ({n}){ext}"
    used.add(candidate)
    return candidate


def _remove_file(path: str) -> None:
    """Молча удалить временный файл (после отдачи ответа)."""
    try:
        os.remove(path)
    except OSError:
        pass


#: Запас свободного места в каталоге экспорта, который не трогаем (256 МБ).
_EXPORT_FREE_MARGIN = 256 * 1024 * 1024
#: Возраст (сек), после которого подвисший ``*.zip`` экспорта можно удалять.
_EXPORT_STALE_AGE = 30 * 60


def _export_temp_dir(bcfg) -> str:
    """Каталог для временного ZIP-экспорта подборки (НЕ ``/tmp``).

    Приоритет: ``browser.export_temp_dir`` из конфига → подкаталог ``export_tmp``
    рядом с ``playlist_path`` (обычно ``/home/pi/radio/data/export_tmp``). При
    невозможности создать каталог - откат на системный temp. Каталог создаётся
    идемпотентно.
    """
    want = str(getattr(bcfg, "export_temp_dir", "") or "").strip()
    if not want:
        playlist_path = str(getattr(bcfg, "playlist_path", "") or "")
        data_dir = os.path.dirname(playlist_path) if playlist_path else ""
        want = os.path.join(data_dir, "export_tmp") if data_dir else tempfile.gettempdir()
    try:
        os.makedirs(want, exist_ok=True)
        return want
    except OSError as exc:
        logger.warning("export-zip: не удалось создать каталог %s: %s", want, exc)
        return tempfile.gettempdir()


def _cleanup_stale_archives(temp_dir: str, max_age: float = _EXPORT_STALE_AGE) -> None:
    """Best-effort удалить подвисшие ``*.zip`` старше ``max_age`` (прерванные скачивания)."""
    try:
        now = time.time()
        for entry in os.scandir(temp_dir):
            if not entry.name.endswith(".zip") or not entry.is_file():
                continue
            try:
                if now - entry.stat().st_mtime > max_age:
                    os.remove(entry.path)
            except OSError:
                pass
    except OSError:
        pass


#: Качество MP3-транскодинга -> аргументы ffmpeg (``V0`` = LAME VBR ~245 kbps).
_MP3_QUALITY_ARGS: dict[str, list[str]] = {
    "V0": ["-q:a", "0"],
    "320k": ["-b:a", "320k"],
    "192k": ["-b:a", "192k"],
}


def _mp3_quality_args(quality) -> list[str]:
    """Аргументы качества ffmpeg по имени из конфига (неизвестное -> ``V0``)."""
    return _MP3_QUALITY_ARGS.get(str(quality or "").strip(), _MP3_QUALITY_ARGS["V0"])


def _ffmpeg_bin(bcfg) -> str | None:
    """Путь к ``ffmpeg``: из ``bcfg.ffmpeg_path`` или из PATH; ``None`` - нет."""
    want = str(getattr(bcfg, "ffmpeg_path", "") or "").strip()
    if want:
        return want
    return shutil.which("ffmpeg")


def _ffmpeg_prefix(ffmpeg: str) -> list[str]:
    """Команда ffmpeg с пониженным приоритетом (не задушить радиопоток).

    Понижаем через ``nice``/``ionice``, если оба есть; иначе - голый ffmpeg
    (мягкая деградация: лучше медленнее, чем совсем никак).
    """
    if shutil.which("nice") and shutil.which("ionice"):
        return ["nice", "-n", "10", "ionice", "-c", "2", "-n", "7", ffmpeg]
    return [ffmpeg]


def _transcode_to_mp3(
    bcfg, temp_dir: str, src_path: str, artist: str, title: str, ffmpeg: str,
) -> str | None:
    """Перекодировать ``src_path`` в MP3 во временный файл ``temp_dir``.

    Теги (``artist``/``title``, ID3v2.3) и парная обложка (``<base>.jpg``) - если
    есть. Возвращает путь к готовому ``.mp3`` либо ``None`` (нет ffmpeg/сбой) -
    вызывающий просто пропускает трек. Огрызки удаляются.
    """
    try:
        fd, out_path = tempfile.mkstemp(suffix=".mp3", dir=temp_dir)
        os.close(fd)
    except OSError as exc:
        logger.warning("export-zip: не создать временный .mp3: %s", exc)
        return None

    cover = library_util.cover_path_for(src_path)
    if not os.path.isfile(cover):
        cover = None

    cmd = [*_ffmpeg_prefix(ffmpeg), "-y", "-i", src_path]
    if cover:
        cmd += ["-i", cover]
    cmd += ["-vn", "-c:a", "libmp3lame", "-id3v2_version", "3"]
    if artist:
        cmd += ["-metadata", f"artist={artist}"]
    if title:
        cmd += ["-metadata", f"title={title}"]
    cmd += _mp3_quality_args(getattr(bcfg, "export_mp3_quality", "V0"))
    if cover:
        cmd += ["-map", "0:a", "-map", "1:v", "-c:v", "copy",
                "-disposition:v", "attached_pic"]
    cmd += [out_path]

    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False
        )
    except (OSError, ValueError) as exc:
        logger.warning("export-zip: ffmpeg не запустился: %s", exc)
        _remove_file(out_path)
        return None
    if proc.returncode != 0 or not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
        _remove_file(out_path)
        return None
    return out_path
