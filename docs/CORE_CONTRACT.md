# FieldGuide / Bunker Core: контракт подключения

Манифест объявляет текстовый поиск, каталог и открытие карточек, но по умолчанию выключен.
Локальный профиль Ops включает только временную копию манифеста и
подключает поиск к Core и Console. Стандартная поставка не меняется.
Общий выпуск до полной приёмки закрыт.
Для реализованных прямых HTTP-маршрутов см. [справочник API](API.md).

## Что подтвердил текущий Core

| Поверхность | Текущий контракт | Решение FieldGuide |
|---|---|---|
| Manifest | `bunker.module/v1`, `external-http`, `http-json-v1`, semver compatibility и health; загрузчик проверяет известные YAML-поля | `id: fieldguide`, `endpoint_env: BUNKER_FIELDGUIDE_URL`, `network.mode: offline`, диапазон `>=0.4.11 <=0.5.1` |
| Agent tools | Core требует authenticated caller и `required_scopes` до вызова; даже read-only tool получает короткоживущий module-specific JWT | Все read tools требуют `fieldguide.read`. Module проверяет HS256, `iss`, `aud=fieldguide`, `exp`, `sid`, `scp`; `sub` - единственный owner ID |
| Tool payload | `POST` получает только schema-validated JSON arguments; результат - `{"ok":true,"result":...}` или стандартная ошибка, максимум 64 KiB | Не принимать `user_id`/`owner_id` из arguments; не возвращать большие фото или страницы через tool |
| Assets/jobs | `bunker.module.jobs/v1` включается только manifest `data_plane`, имеет фиксированные `/assets`, `/jobs`, SSE/Range и owner-bound JWT | Фото и долгое VLM-определение проходят через assets/jobs с `Idempotency-Key`, не через синхронный tool |
| UI views/commands | Дополнительные маршруты требуют точного объявления в `data_plane.views`/`commands`; views только `.read` scopes | `POST /v1/modules/fieldguide/search`, `/catalog` и `/card` требуют `fieldguide.read`. Маршруты полевого дневника относятся к Field Journal. |
| Backup/restore | `bunker.module.operations/v1` объявляется отдельно; backup/restore вызываются админом через Core и обрабатываются модулем | Не объявлять до реализации FG-16; stateful выпуск должен иметь оба метода, проверку snapshot и атомарный restore |

Источники контракта в репозитории `bunker-ai`:
`backend/internal/modruntime/manifest.go`,
`backend/internal/modruntime/httpjson.go`,
`contracts/module-jobs-v1.json`,
`contracts/module-operations-v1.json` и
`docs/foundation/MODULE_VIEW_ROUTES.md`.

В Core есть расхождение: Go manifest loader принимает `operations` и
`data_plane.views`/`commands`, а отдельная JSON Schema
`backend/modules/schema/module-manifest-v1.schema.json` этих полей пока не
описывает. В FG-05 проверять manifest через `cmd/module-validator`, не считать
одну JSON Schema достаточной. Синхронизацию schema оформить отдельной задачей
Core, без скрытого изменения его в этом репозитории.

## Развитие manifest по этапам

1. **FG-05:** реализован отключенный `module.yaml` с `/health/ready` и
   `fieldguide.capabilities`; auth, readiness и офлайн-старт проверяются
   тестами. Пока нет persistent data, `operations` не объявлены.
2. **FG-08e / FG-17a:** локальный текстовый поиск использует контракт ниже.
   В отдельном профиле поиск зарегистрирован как read-only view Core.
   `fieldguide.find_procedure` останется отдельным инструментом после
   независимой проверки карточек и подтверждения предпосылок.
3. **Задачи с фото:** идентификация при отдельном допуске может использовать
   `POST /assets` и `POST /jobs` без сохранения личного журнала.
4. **FG-13:** добавить read tool `fieldguide.suggest_recipe` после тестов:
   вход - непустой `known_ingredients[]`, доступные `equipment[]`, ограничения;
   выход - `recipes[]` с источником и `missing_ingredients[]`. Нельзя
   превращать фото-гипотезу в подтвержденный ингредиент.
5. **FG-16:** добавить `operations` с `backup` и `restore`, scope
   `fieldguide.operations.backup|restore`, module base path `/v1/operations`.
   State-changing admin routes требуют `Idempotency-Key`; restore также
   `X-Bunker-Confirm-Module: fieldguide`. Миграции объявлять только с
   `bunker.module.migrations/v1`, точной target revision и `reversible: true`.

Права пользователя выдаются через Core module scopes. Справочный поиск
требует `fieldguide.read` и подписанный модульный токен. Маршруты дневника,
его права и база принадлежат отдельному модулю `field-journal`.

### Прямой текстовый поиск пилота

При `FIELDGUIDE_PILOT_REFERENCE_PACK=/absolute/path/to/moscow-oblast`
модуль до открытия порта загружает закреплённый внутренний Markdown-пакет.
Можно также указать абсолютный путь [базового походного пакета](CAMP_BASICS_PILOT.md).
Изменённый или синтетический пакет не допускается. Без явной настройки
`POST /tools/search` не существует. Для запроса нужен подписанный bearer
token со scope `fieldguide.read`. Тело: `{"query":"Что такое земляника зеленая?","region":"RU-MOS","limit":1}`;
`query`: до 256 символов, `region`: явный код, `limit`: 1-5, по умолчанию 5.
Другие поля, в том числе владелец и класс доступа страницы, запрещены.

В `result`: `status` (`matches|insufficient_evidence|outside_pilot_region`),
`region`, `pack_id`, `pack_version`, `items`. Карточка содержит
`citation_id`, `page_ref`, `title`, `source_title`, `source_uri`,
`edition` и `body_markdown` (ссылки на источники внутри).
Показываются только страницы `reference`; прямой API не вызывает
LLM или модель эмбеддингов, результат
не содержит личных наблюдений. Поиск лексический: приводятся регистр и
«ё/е», убираются несколько вводных слов, но нет общего понимания
синонимов и склонений. Console показывает Markdown без HTML и без
автоматической подгрузки материалов по ссылкам.

В отдельном dev-профиле Console после пустой выдачи может вызвать
локальную LLM через существующий маршрут Core `/v1/chat/completions`.
Модель получает только вопрос и список заголовков, а не доступ к данным
модуля. При выборе заголовка Console повторяет поиск с теми же правами,
регионом и ограничением выдачи; принимает результат только из той же
версии пакета. Это не векторный индекс, не вызов модели из FieldGuide
и не новое право или capability. См. [состояние поиска](SEARCH.md).

Единая библиотека использует тот же read-only view и scope. Она
подключается вместо пилота по точным пути и SHA-256 поколения и
может вернуть ответ из источников прямо через FieldGuide. Оба профиля
не меняют права и состав выпуска. См. [сборку библиотеки](SEARCH.md).

## Граница с Geo и DataClerk

FieldGuide не читает их базы и не получает их signing keys. Пользовательский
orchestrator или Console вызывает Geo/DataClerk через их собственные Core
маршруты и, если пользователь это разрешил, передает FieldGuide только
ограниченные регион/координату либо ссылку на результат. Текущий token для
`fieldguide` имеет audience `fieldguide` и не может служить пропуском в Geo
или DataClerk. Прямые вызовы между модулями от имени пользователя отложены
до отдельного протокола делегирования; отсутствие соседних модулей не должно
ломать локальный справочник.

FieldGuide не сохраняет треки, точки или наблюдения. При наличии Geo
регион поиска можно передавать как код; без Geo регион задаётся вручную.

Не публиковать `fieldguide.identify_observation` как синхронный agent tool:
идентификация создает длительную job, а `http-json-v1` не передает ей
идемпотентность из tool-call. Первое включение - через authenticated jobs
маршрут, где Core уже требует `Idempotency-Key`.

Локальная проверка Core: `go run ./cmd/module-validator --core-version 0.4.11
/path/to/bunker-module-fieldguide/module.yaml` из `bunker-ai/backend`.
CI модуля не пытается читать приватный Core через ограниченный токен Actions:
он проверяет поля manifest локальным contract smoke, unit/HTTP-тесты и
контейнер без сети. Повторять Go-валидацию при изменении manifest и перед
включением в конкретную версию Core обязательно.
