"""Симуляция N браузерных пользователей (8082) без внешнего сервера.

Гоняем in-process Flask-приложение ``radio.browser`` + реальный ``BrowserFetcher``
против мок-фермы сервера, эмулирующей чужой ``pi.py``: приём ``request.txt``,
последовательная (по одному каналу) сборка волны из 6 треков, локализованные
заголовки в манифесте, дедуп по ``known.txt``, удаление старой пачки.

Время виртуальное (ускоряем): все модули используют ``import time; time.time()``,
поэтому подменяем ``time.time`` глобально. Лимиты — боевые (cooldown 180,
pending 300, poll 10, list_target 3, stall 120).

Запуск (из корня репозитория):
    .venv\\Scripts\\python.exe tools\\sim_users.py --mode mock
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from radio.browser import state as bstate  # noqa: E402
from radio.browser.config import BrowserConfig  # noqa: E402
from radio.browser.fetcher import BrowserFetcher, _BrowserWaveFetcher  # noqa: E402
from radio.browser.webapp import create_app  # noqa: E402
from radio.config import Config  # noqa: E402
from radio import library_util, titles  # noqa: E402

# --- каталоги жанров -------------------------------------------------------
# real — как сервер сохранит файл; en — локализованное название в манифесте
# (сервер шлёт англ. заголовок, а файл качает кириллицей). en применяем только
# к не-известным (скачиваемым) трекам, иначе Pi не сопоставил бы локализованный
# заголовок с библиотекой.

CATALOGS: dict[str, list[tuple[str, str | None]]] = {
    "rock": [
        ("Кино - Группа крови", "Kino - Gruppa Krovi"),
        ("Кино - Звезда по имени Солнце", None),
        ("Наутилус Помпилиус - Крылья", "Nautilus Pompilius - Wings"),
        ("Алиса - Трасса Е-95", None),
        ("ДДТ - Что такое осень", "DDT - Chto takoye osen"),
        ("Чайф - Аргентина - Ямайка 5:0", None),
        ("Сплин - Выхода нет", None),
        ("Ленинград - www", "Leningrad - www"),
        ("Би-2 - Полковнику никто не пишет", None),
        ("Мумий Тролль - Владивосток 2000", None),
        ("Земфира - Искала", "Zemfira - Iskala"),
        ("Кипелов - Я свободен", None),
    ],
    "pop": [
        ("Руки Вверх! - 18 мне уже", "Ruki Vverh - 18 mne uzhe"),
        ("Руки Вверх! - Крошка моя", None),
        ("Иванушки International - Тополиный пух", None),
        ("Андрей Губин - Мальчик-бродяга", None),
        ("Валерий Меладзе - Се ля ви", "Valery Meladze - Se la vie"),
        ("Владимир Пресняков - Странник", None),
        ("Hi-Fi - Не дано", "Hi-Fi - Ne dano"),
        ("Вирус - Ты меня не ищи", None),
        ("Демо - Солнышко", None),
        ("Отпетые мошенники - Люби меня, люби", None),
        ("Тату - Нас не догонят", "t.A.T.u. - Nas ne dogonyat"),
        ("Блестящие - Апельсиновый рай", None),
    ],
    "disco": [
        ("Ottawan - Hands Up", None),
        ("Boney M. - Rasputin", None),
        ("Baccara - Yes Sir, I Can Boogie", None),
        ("Sandra - Maria Magdalena", None),
        ("Modern Talking - Cheri Cheri Lady", None),
        ("C.C. Catch - Strangers by Night", None),
        ("Bad Boys Blue - You're a Woman", None),
        ("Joy - Touch by Touch", None),
        ("Eruption - One Way Ticket", None),
        ("Джейсон - Дискотека", "Jason - Diskoteka"),
        ("Стрелки - Ты бросил меня", None),
        ("Кар-Мэн - Лондон, гудбай", None),
    ],
    "retro": [
        ("Алла Пугачёва - Миллион алых роз", "Alla Pugacheva - Million alykh roz"),
        ("Алла Пугачёва - Позови меня с собой", None),
        ("София Ротару - Хуторянка", None),
        ("Валерий Леонтьев - Казанова", "Valery Leontiev - Kazanova"),
        ("Ирина Аллегрова - Угонщица", None),
        ("Филипп Киркоров - Зайка моя", None),
        ("Ласковый май - Белые розы", "Laskovyi Mai - Belye rozy"),
        ("Мираж - Музыка нас связала", None),
        ("Комбинация - Бухгалтер", None),
        ("Технология - Странные танцы", None),
        ("Маленький принц - Мы встретимся снова", None),
        ("Игорь Николаев - Выпьем за love", None),
    ],
}


class Clock:
    def __init__(self, start: float = 1_700_000_000.0):
        self.t = start

    def time(self) -> float:
        return self.t


class Channel:
    def __init__(self, remote_dir: str, catalog: str):
        self.dir = remote_dir
        self.catalog = catalog
        self.files: dict[str, bytes] = {}
        self.manifest = ""
        self.request: str | None = None
        self.request_at = 0.0
        self.known = ""
        self.build: dict | None = None
        self.wave_index = 0
        self.builds = 0
        self.ensured = 0
        self.request_times: list[float] = []
        self.build_starts: list[float] = []


class Farm:
    """Мок чужого ``pi.py``: каналы обслуживаются ПО ОДНОМУ (самый старый request первым)."""

    MANIFEST_LAT = 12.0
    FILE_LAT = 5.0

    def __init__(self, clock: Clock, catalogs_for: dict[str, str]):
        self.clock = clock
        self.channels: dict[str, Channel] = {}
        self._catalogs_for = catalogs_for
        self._building: Channel | None = None
        self.builds_total = 0
        self.build_durations: list[float] = []

    # --- фабрика MusicServer -------------------------------------------
    def handle(self, scfg):
        remote_dir = getattr(scfg, "remote_dir", scfg)
        ch = self.channels.get(remote_dir)
        if ch is None:
            ch = Channel(remote_dir, self._catalogs_for.get(remote_dir, "pop"))
            self.channels[remote_dir] = ch
        return _Handle(self, ch)

    # --- работа сервера ------------------------------------------------
    def step(self) -> None:
        now = self.clock.t
        if self._building is not None:
            self._advance_build(self._building, now)
            if self._building.build is None:
                self._building = None
            return
        cands = [c for c in self.channels.values() if c.request and c.build is None]
        if not cands:
            return
        ch = min(cands, key=lambda c: c.request_at)
        self._start_build(ch, now)
        self._building = ch

    def _known_set(self, ch: Channel) -> set[str]:
        return {ln.strip() for ln in ch.known.splitlines() if ln.strip()}

    def _is_known(self, ch: Channel, real: str) -> bool:
        n = titles.normalize_title(real)
        if not n:
            return False
        ks = self._known_set(ch)
        if n in ks:
            return True
        if len(n) >= 10:
            for k in ks:
                if n in k or k in n:
                    return True
        return False

    def _start_build(self, ch: Channel, now: float) -> None:
        start = ch.wave_index % len(CATALOGS[ch.catalog])   # сдвиг на 1 → волны РАЗНЫЕ
        wave = [CATALOGS[ch.catalog][(start + i) % len(CATALOGS[ch.catalog])] for i in range(6)]
        ch.files.clear()          # pi.py при новой пачке удаляет СТАРЫЕ файлы
        ch.wave_index += 1
        ch.builds += 1
        self.builds_total += 1
        ch.build_starts.append(now)
        ch.build = {
            "start": now,
            "manifest_at": now + self.MANIFEST_LAT,
            "manifest_done": False,
            "wave": wave,
            "download_queue": [],
            "next_file_at": 0.0,
        }

    def _advance_build(self, ch: Channel, now: float) -> None:
        b = ch.build
        assert b is not None
        if not b["manifest_done"]:
            if now < b["manifest_at"]:
                return
            lines = []
            queue = []
            for real, en in b["wave"]:
                known = self._is_known(ch, real)
                display = (en or real) if not known else real
                lines.append(display)
                if not known:
                    queue.append(real)
            ch.manifest = "\n".join(lines)
            ch.request = None           # сервер скушал запрос
            b["manifest_done"] = True
            b["download_queue"] = queue
            b["next_file_at"] = now + self.FILE_LAT
            return
        if b["download_queue"]:
            if now < b["next_file_at"]:
                return
            real = b["download_queue"].pop(0)
            ch.files[real + ".ogg"] = b"x"
            b["next_file_at"] = now + self.FILE_LAT
            return
        # готово
        self.build_durations.append(now - b["start"])
        ch.build = None

    def building_channel(self) -> str | None:
        return None if self._building is None else self._building.dir


class _Handle:
    """Вид канала под интерфейс MusicServer (использует Farm)."""

    def __init__(self, farm: Farm, ch: Channel):
        self._farm = farm
        self._ch = ch

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def ensure_dir(self):
        self._ch.ensured += 1

    def list_files(self):
        out = list(self._ch.files)
        if self._ch.manifest:
            out.append("playlist.txt")
        if self._ch.request is not None:
            out.append("request.txt")
        if self._ch.known:
            out.append("known.txt")
        return out

    def read_text(self, name):
        if name == "playlist.txt":
            return self._ch.manifest
        if name == "request.txt":
            return self._ch.request
        if name == "known.txt":
            return self._ch.known
        return None

    def exists(self, name):
        if name == "playlist.txt":
            return bool(self._ch.manifest)
        if name == "request.txt":
            return self._ch.request is not None
        if name == "known.txt":
            return bool(self._ch.known)
        return name in self._ch.files

    def put_request(self, text):
        if not text.strip():
            raise ValueError("empty")
        self._ch.request = text
        self._ch.request_at = self._farm.clock.t
        self._ch.request_times.append(self._farm.clock.t)

    def put_text(self, name, text):
        if name == "known.txt":
            self._ch.known = text

    def download(self, name, dest_dir):
        Path(dest_dir).mkdir(parents=True, exist_ok=True)
        local = Path(dest_dir) / name
        local.write_bytes(self._ch.files.get(name, b"x"))
        return str(local)

    def delete(self, name):
        self._ch.files.pop(name, None)


def _make_cfg(tmp: Path) -> Config:
    c = Config()
    c.paths.base = str(tmp)
    c.paths.library = str(tmp / "library")
    c.paths.playlists = str(tmp / "playlists")
    c.paths.sounds = str(tmp / "sounds")
    c.paths.tts_cache = str(tmp / "tts_cache")
    c.paths.data = str(tmp / "data")
    c.paths.schedule_file = str(tmp / "schedule.txt")
    c.paths.holiday_file = str(tmp / "holiday.txt")
    c.paths.birthday_file = str(tmp / "birthday.txt")
    for p in (c.paths.library, c.paths.playlists, c.paths.sounds, c.paths.tts_cache, c.paths.data):
        Path(p).mkdir(parents=True, exist_ok=True)
    return c


USERS = [
    {"sid": "sim-rock", "catalog": "rock", "seed": "Кино - Группа крови", "genre": "рок"},
    {"sid": "sim-pop", "catalog": "pop", "seed": "Руки Вверх! - 18 мне уже", "genre": "поп 2000-х"},
    {"sid": "sim-disco", "catalog": "disco", "seed": "Ottawan - Hands Up", "genre": "диско"},
    {"sid": "sim-retro", "catalog": "retro", "seed": "Алла Пугачёва - Миллион алых роз", "genre": "ретро"},
]


def run_mock(skip_every: float, dt: float, tmax: float, target_waves: int, legacy: bool = False):
    real_time = time.time
    clock = Clock()
    time.time = clock.time  # type: ignore[assignment]
    try:
        if legacy:
            def _legacy_set_pending(self, pending, ttl=None):
                bstate.set_pending(self._cfg, pending, ttl=ttl, sid=self._sid)
            _BrowserWaveFetcher._set_pending = _legacy_set_pending
        tmp = Path(tempfile.mkdtemp(prefix="radio_sim_"))
        cfg = _make_cfg(tmp)
        bcfg = BrowserConfig(
            multiuser=True,
            channels_root="/tmp/web",
            list_target=3,
        )
        catalogs_for = {f"/tmp/web/{u['sid']}": u["catalog"] for u in USERS}
        farm = Farm(clock, catalogs_for)
        base_scfg = __import__("dataclasses").replace(cfg.music_server, remote_dir=bcfg.remote_dir)

        app = create_app(cfg, bcfg, base_scfg, server_factory=farm.handle)
        app.testing = True
        client = app.test_client()

        fetcher = BrowserFetcher(cfg, bcfg, base_scfg, server_factory=farm.handle)

        def H(sid):
            return {"X-Client-Id": sid}

        # стартовые заказы
        for u in USERS:
            r = client.post("/api/browser/order", json={"query": u["seed"]}, headers=H(u["sid"])).get_json()
            print(f"[order] {u['sid']:10s} ({u['genre']:9s}) seed={u['seed']!r} -> {r}")

        cl = {u["sid"]: {"last_skip": -1e9, "waves": set(), "wave_list": [], "skips": 0,
                         "one_since": None, "episodes": [], "fallback_since": None, "fallbacks": 0,
                         "orders": 0, "max_one": 0.0, "hungry_since": None, "hungry_seconds": 0.0,
                         "hungry_episodes": []}
              for u in USERS}
        t_fetch = -1e9
        t0 = clock.t

        n_steps = int(tmax / dt)
        for _ in range(n_steps):
            now = clock.t
            farm.step()
            if now - t_fetch >= 10.0:            # poll_interval боевой = 10с
                fetcher.tick()
                t_fetch = now
            # клиенты жмут перемотку
            for u in USERS:
                sid = u["sid"]
                c = cl[sid]
                q = bstate.get_queue(cfg, sid)
                n = len(q)
                # детекторы
                if n >= 2 and now - c["last_skip"] >= skip_every:
                    client.post("/api/browser/advance", json={"id": q[0]}, headers=H(sid))
                    c["skips"] += 1
                    c["last_skip"] = now
                # волна
                sig, tl, cur, stall = bstate.wave(cfg, sid)
                if sig and sig not in c["waves"]:
                    c["waves"].add(sig)
                    c["wave_list"].append({"t": round(now - t0, 1), "sig": sig[:8], "titles": tl})
                # локальные <=1
                if n <= 1:
                    if c["one_since"] is None:
                        c["one_since"] = now
                else:
                    if c["one_since"] is not None:
                        dur = now - c["one_since"]
                        c["episodes"].append({"start": c["one_since"], "dur": dur})
                        c["max_one"] = max(c["max_one"], dur)
                        c["one_since"] = None
                pending = bstate.is_pending(cfg, sid)
                ch = farm.channels.get(f"/tmp/web/{sid}")
                req = bool(ch and ch.request is not None)
                nserv = sum(1 for k in (ch.files if ch else {}) if k.endswith(".ogg"))
                remain = len(bstate.remaining(cfg, sid))
                if n == 0:
                    if c["fallback_since"] is None:
                        c["fallback_since"] = now
                elif c["fallback_since"] is not None:
                    c["fallback_since"] = None
                # «голоден и заглушён»: буфер <=1, волна исчерпана, на сервере пусто,
                # запроса нет и pending снят — фетчер обязан заказать, но не может
                # (это ядро «залипания на 1 песне»).
                hungry = (n <= 1 and remain == 0 and nserv == 0 and not pending and not req)
                if hungry:
                    if c["hungry_since"] is None:
                        c["hungry_since"] = now
                elif c["hungry_since"] is not None:
                    dur = now - c["hungry_since"]
                    c["hungry_seconds"] += dur
                    if dur >= 30:
                        c["hungry_episodes"].append(round(dur, 1))
                    c["hungry_since"] = None
            clock.t += dt
            if all(len(cl[u["sid"]]["waves"]) >= target_waves for u in USERS):
                break

        # финализация эпизодов
        now = clock.t
        for u in USERS:
            c = cl[u["sid"]]
            if c["one_since"] is not None:
                dur = now - c["one_since"]
                c["episodes"].append({"start": c["one_since"], "dur": dur})
                c["max_one"] = max(c["max_one"], dur)
            if c["hungry_since"] is not None:
                c["hungry_seconds"] += now - c["hungry_since"]
                c["hungry_since"] = None
            if c["fallback_since"] is not None:
                c["fallbacks"] = now - c["fallback_since"]
            c["episodes"].sort(key=lambda e: e["dur"], reverse=True)

        def _ch_times(sid, attr):
            ch = farm.channels.get(f"/tmp/web/{sid}")
            return [round(t - t0, 1) for t in (getattr(ch, attr) if ch else [])]

        report = {
            "mode": "mock",
            "legacy_throttle": legacy,
            "elapsed_fake": round(now, 1),
            "server_builds": farm.builds_total,
            "users": {u["sid"]: {
                "genre": u["genre"],
                "waves_seen": len(cl[u["sid"]]["waves"]),
                "wave_arrivals_sec": [w["t"] for w in cl[u["sid"]]["wave_list"]],
                "requests_sent_sec": _ch_times(u["sid"], "request_times"),
                "server_build_start_sec": _ch_times(u["sid"], "build_starts"),
                "skips": cl[u["sid"]]["skips"],
                "max_single_episode_sec": round(cl[u["sid"]]["max_one"], 1),
                "single_episodes_over_30s": [round(e["dur"], 1) for e in cl[u["sid"]]["episodes"]
                                             if e["dur"] >= 30][:8],
                "hungry_seconds": round(cl[u["sid"]]["hungry_seconds"], 1),
                "hungry_episodes_over_30s": cl[u["sid"]]["hungry_episodes"][:8],
                "fallback_seconds": round(cl[u["sid"]]["fallbacks"], 1),
                "server_builds": (lambda ch: ch.builds if ch else 0)(
                    farm.channels.get(f"/tmp/web/{u['sid']}")),
                "final_queue": bstate.get_queue(cfg, u["sid"]),
                "final_wave_remaining": bstate.remaining(cfg, u["sid"]),
            } for u in USERS},
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        out = Path(os.environ.get("TEMP", ".")) / "radio_sim_mock.json"
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nreport -> {out}")
        return report
    finally:
        time.time = real_time  # type: ignore[assignment]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["mock", "live"], default="mock")
    ap.add_argument("--skip-every", type=float, default=3.0)
    ap.add_argument("--dt", type=float, default=1.0)
    ap.add_argument("--tmax", type=float, default=7200.0)
    ap.add_argument("--waves", type=int, default=3)
    ap.add_argument("--legacy-throttle", action="store_true")
    args = ap.parse_args()
    if args.mode == "mock":
        run_mock(args.skip_every, args.dt, args.tmax, args.waves, args.legacy_throttle)
    else:
        print("live mode not implemented yet")


if __name__ == "__main__":
    main()
