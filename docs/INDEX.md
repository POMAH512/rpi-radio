# Документация проекта `radio`

Карта документации проекта. Начните с
[`../README.md`](../README.md) (что это и быстрый старт), затем - по теме.

Проект сейчас - **браузерный канал 8082**: звук играет в браузере клиента (телефон/ПК), а
Raspberry Pi 5 отдаёт веб-приложение и держит серверную очередь/библиотеку. Старый канал
8081 (MPD + BT-колонка JBL, расписание/погода/TTS) вынесен в отдельный проект для
Raspberry Pi 3 + AIY Voice Kit и в этом репозитории не хранится.

| Файл | О чём |
|---|---|
| [`../README.md`](../README.md) | Пользовательское описание: что это, как пользоваться, URL, быстрый старт. |
| [architecture/ARCHITECTURE.md](architecture/ARCHITECTURE.md) | Как устроен браузерный канал 8082: потоки, хранилища, алгоритм волны, мультиюзер, названия, обложки, HTTP API. Архив 8081 - только указателем. |
| [operations/OPERATIONS.md](operations/OPERATIONS.md) | Эксплуатация: доступ/хелперы, systemd, деплой с откатом, статика, Samba, внешний доступ/админ, диагностика, грабли. |
| [operations/SERVER_CONTRACT.md](operations/SERVER_CONTRACT.md) | Внешний сервер музыки (наш `youtubot`, Docker): порядок взаимодействия, файловый контракт, дедуп (`normalize_title`/`is_known`/`known.txt`). |
| [operations/TESTING.md](operations/TESTING.md) | Как гонять тесты, фикстуры/моки, чего нет (JS). |
| [history/CHANGELOG.md](history/CHANGELOG.md) | История изменений по коммитам/темам. |
| [architecture/SPEC.md](architecture/SPEC.md) | Спецификация модулей браузерного канала 8082 (контракты). |
| [`../config.example.yaml`](../config.example.yaml) | Шаблон конфига со всеми ключами и комментариями. |

## Коротко
- Доступ/деплой - только через хелперы `../tools/rpi_{run,put,put_dir}.py`.
- Единственный боевой сервис радио - `radio-browser.service` (порт 8082).
- Тесты: `.venv\Scripts\python.exe -m pytest tests -q` (как запускать и что покрыто -
  [operations/TESTING.md](operations/TESTING.md)).
