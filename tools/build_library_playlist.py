"""Сборка ``library_playlist.json`` для отдельного плеера библиотеки (8082).

Перечисляет аудио в двух корнях на Pi - внутренней библиотеке
(``/home/pi/radio/library``) и архиве на SSD (``/media/pi/1TB/Music``) -
выбирает N треков ``disk`` и N ``internal`` (без повторов) и атомарно
записывает JSON в ``/home/pi/radio/data/library_playlist.json``.

Формат трека::

    {"id": "internal:<file>", "source": "internal|disk", "file": "<file>",
     "title": "...", "artist": "...", "cover": true|false, "duration": null}

Секреты - только из окружения (``RPI_IP``/``RPI_USER``/``RPI_PASS``); в
репозиторий не попадают. Запуск (Windows)::

    $env:RPI_PASS="..."; python tools/build_library_playlist.py

Опции: ``--disk N --internal N --seed S --out <remote path>``.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import random
import stat
import sys
import time

import paramiko

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

LIB = "/home/pi/radio/library"
SSD = "/media/pi/1TB/Music"
OUT = "/home/pi/radio/data/library_playlist.json"
AUDIO_EXTS = (".ogg", ".mp3", ".flac", ".m4a", ".aac", ".opus", ".wav")


def _is_reg(attr) -> bool:
    mode = getattr(attr, "st_mode", None)
    return mode is not None and stat.S_ISREG(mode)


def audio_files(sftp, directory: str) -> list[str]:
    try:
        attrs = sftp.listdir_attr(directory)
    except OSError:
        return []
    return sorted(
        a.filename for a in attrs
        if _is_reg(a) and a.filename.lower().endswith(AUDIO_EXTS)
    )


def _cover_exists(sftp, directory: str, name: str) -> bool:
    base = os.path.splitext(name)[0]
    try:
        sftp.stat(posixpath.join(directory, base + ".jpg"))
        return True
    except OSError:
        return False


def make_entry(sftp, source: str, root: str, name: str) -> dict:
    base = os.path.splitext(name)[0]
    artist = base.split(" - ", 1)[0] if " - " in base else ""
    return {
        "id": f"{source}:{name}",
        "source": source,
        "file": name,
        "title": base,
        "artist": artist,
        "cover": _cover_exists(sftp, root, name),
        "duration": None,
    }


def build(sftp, n_disk: int, n_internal: int, seed: int) -> tuple[dict, dict]:
    ssd = audio_files(sftp, SSD)
    lib = audio_files(sftp, LIB)
    if len(ssd) < n_disk:
        raise SystemExit(f"на SSD только {len(ssd)} аудио < {n_disk}")
    disk = random.Random(seed).sample(ssd, n_disk)
    pool = [f for f in lib if f not in set(disk)]
    if len(pool) < n_internal:
        raise SystemExit(f"во внутренней библиотеке только {len(pool)} свободных < {n_internal}")
    internal = random.Random(seed + 1).sample(pool, n_internal)

    tracks = (
        [make_entry(sftp, "disk", SSD, n) for n in disk]
        + [make_entry(sftp, "internal", LIB, n) for n in internal]
    )
    payload = {
        "version": 1,
        "name": "library",
        "generated_by": "tools/build_library_playlist.py",
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "tracks": tracks,
    }
    stats = {"ssd": len(ssd), "lib": len(lib), "disk": len(disk), "internal": len(internal)}
    return payload, stats


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--disk", type=int, default=25)
    ap.add_argument("--internal", type=int, default=25)
    ap.add_argument("--seed", type=int, default=512)
    ap.add_argument("--out", default=OUT)
    ap.add_argument("--host", default=os.environ.get("RPI_IP", "192.168.1.180"))
    ap.add_argument("--user", default=os.environ.get("RPI_USER", "pi"))
    ap.add_argument(
        "--known-hosts",
        default=os.path.expanduser("~/.ssh/known_hosts"),
        help="дополнительный known_hosts (по умолчанию ~/.ssh/known_hosts)",
    )
    args = ap.parse_args()

    password = os.environ.get("RPI_PASS")
    if not password:
        return print("RPI_PASS не задан (env)") or 2

    known_hosts = os.path.expanduser(args.known_hosts) if args.known_hosts else ""
    ssh = paramiko.SSHClient()
    ssh.load_system_host_keys()
    if known_hosts and os.path.isfile(known_hosts):
        ssh.load_host_keys(known_hosts)
    # Строгая проверка host key: незнакомый сервер = отказ (TOFU вручную).
    ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
    try:
        ssh.connect(args.host, username=args.user, password=password, timeout=25)
    except paramiko.SSHException as exc:
        print(f"SSH: не удалось подключиться к {args.host}: {exc}")
        print(f"  host key не принят? добавьте его: ssh-keyscan {args.host} >> {known_hosts}")
        return 1
    try:
        sftp = ssh.open_sftp()
        payload, stats = build(sftp, args.disk, args.internal, args.seed)
        text = json.dumps(payload, ensure_ascii=False, indent=2)

        tmp = args.out + ".tmp"
        with sftp.open(tmp, "w") as fh:
            fh.write(text)
        try:
            sftp.posix_rename(tmp, args.out)
        except (OSError, IOError):
            sftp.rename(tmp, args.out)

        # Проверка: читаем обратно.
        with sftp.open(args.out, "r") as fh:
            back = json.loads(fh.read().decode("utf-8"))
        n = len(back["tracks"])
        assert n == args.disk + args.internal, f"в файле {n} треков"
        assert len({t["id"] for t in back["tracks"]}) == n, "дубли id"
        print(f"OK -> {args.out}")
        print(f"  источники: SSD={stats['ssd']} library={stats['lib']}")
        print(f"  выбрано: disk={stats['disk']} internal={stats['internal']} total={n}")
        print("  first:", json.dumps(back["tracks"][0], ensure_ascii=False))
        print("  last :", json.dumps(back["tracks"][-1], ensure_ascii=False))
    finally:
        ssh.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
