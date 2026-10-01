# Документация проекта `radio`

Карта доков для передачи разработки другому агенту/человеку. Начни с
[`../<notes-file>`](../<notes-file>) (правила, доступ, критичные инварианты), затем — по теме.

| Файл | О чём |
|---|---|
| [`../<notes-file>`](../<notes-file>) | **Главный хэндбук**: назначение, доступ к Pi, раскладка, стек, ключевые инварианты, деплой. |
| [`../README.md`](../README.md) | Пользовательское описание: что это, как пользоваться, URL, быстрый старт. |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Как устроено: два канала (8081/8082), потоки, хранилища, алгоритм волны, мультиюзер, названия, обложки, HTTP API. |
| [OPERATIONS.md](OPERATIONS.md) | Эксплуатация: доступ/хелперы, systemd, деплой с откатом, статика, Samba, внешний доступ/админ, диагностика, грабли. |
| [SERVER_CONTRACT.md](SERVER_CONTRACT.md) | Внешний сервер музыки: файловый контракт, патч `pi.py`, дедуп (`normalize_title`/`is_known`/`known.txt`). |
| [TESTING.md](TESTING.md) | Как гонять тесты, фикстуры/моки, чего нет (JS). |
| [CHANGELOG.md](CHANGELOG.md) | История изменений по коммитам/темам. |
| [ROADMAP.md](ROADMAP.md) | Что не сделано/отложено, идеи, как продолжить. |
| [SPEC.md](SPEC.md) | Ранняя модульная спецификация (историческая; актуальное — в ARCHITECTURE.md). |
| [LEGACY_NOTES.md](LEGACY_NOTES.md) | Заметки о легаси‑прототипе `internet_radio` (что откуда взято). |
| [`../config.example.yaml`](../config.example.yaml) | Шаблон конфига со всеми ключами и комментариями. |

## TL;DR для агента
- Опасность №1: **не трогать docker‑контейнеры** на Pi (`flat_finder_*`, `hiddify`).
- Доступ/деплой — только через хелперы `../tools/rpi_{run,put,put_dir}.py`.
- Тесты: `.venv\Scripts\python.exe -m pytest tests -q` (308 passed).
- Перед пушем — `D:\AI\.opencode\scripts\secret_scan.ps1`.
- Секреты — в `config.yaml`/env, в git не коммитить.
