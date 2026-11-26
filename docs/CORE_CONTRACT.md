# FieldGuide / Bunker Core: контракт подключения

**Срез:** 25 ноября 2026 года, Core `0.4.11`. Минимальный endpoint
существует, но [manifest](../module.yaml) остается отключенным: полезных
функций и проверенного корпуса еще нет. Включать его до полной приемки нельзя.

## Что подтвердил текущий Core

| Поверхность | Текущий контракт | Решение FieldGuide |
|---|---|---|
| Manifest | `bunker.module/v1`, `external-http`, `http-json-v1`, semver compatibility и health; загрузчик проверяет известные YAML-поля | `id: fieldguide`, `endpoint_env: BUNKER_FIELDGUIDE_URL`, `network.mode: offline`, начальный диапазон `>=0.4.11 <0.5.0` |
| Agent tools | Core требует authenticated caller и `required_scopes` до вызова; даже read-only tool получает короткоживущий module-specific JWT | Все read tools требуют `fieldguide.read`. Module проверяет HS256, `iss`, `aud=fieldguide`, `exp`, `sid`, `scp`; `sub` - единственный owner ID |
| Tool payload | `POST` получает только schema-validated JSON arguments; результат - `{"ok":true,"result":...}` или стандартная ошибка, максимум 64 KiB | Не принимать `user_id`/`owner_id` из arguments; не возвращать большие фото или страницы через tool |
| Assets/jobs | `bunker.module.jobs/v1` включается только manifest `data_plane`, имеет фиксированные `/assets`, `/jobs`, SSE/Range и owner-bound JWT | Фото и долгое VLM-определение проходят через assets/jobs с `Idempotency-Key`, не через синхронный tool |
| UI views/commands | Дополнительные маршруты требуют точного объявления в `data_plane.views`/`commands`; views только `.read` scopes | Наблюдения читать через views, менять через commands; ACL повторять внутри модуля |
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
2. **FG-08:** добавить read tools `fieldguide.search` и
   `fieldguide.find_procedure` после проверки цитат и safety gate. Их аргументы:
   `query` (1-512 символов), опциональный `region_id` (до 64 символов),
   `limit` (1-10). Результат: `items[]` с `source_id`, `edition`, `page_ref`,
   `snippet`, `pack_version`, плюс `completeness` (`complete|partial|none`).
   Любой item без проверяемой ссылки исключается. Отсутствие источника -
   `items: []`, `completeness: none`, не выдуманный ответ.
3. **FG-10:** добавить `data_plane.protocol: bunker.module.jobs/v1`,
   `base_path: /v1`; `GET /observations`, `GET /observations/{observation-id}`
   как views с `fieldguide.read`; `POST /observations`,
   `PATCH /observations/{observation-id}` как commands с `fieldguide.edit`,
   `DELETE /observations/{observation-id}` с `fieldguide.delete`.
   Commands требуют idempotency key. Фото поступают через фиксированный
   `POST /assets` + resumable content, идентификация - `POST /jobs`.
4. **FG-13:** добавить read tool `fieldguide.suggest_recipe` после тестов:
   вход - непустой `known_ingredients[]`, доступные `equipment[]`, ограничения;
   выход - `recipes[]` с источником и `missing_ingredients[]`. Нельзя
   превращать фото-гипотезу в подтвержденный ингредиент.
5. **FG-16:** добавить `operations` с `backup` и `restore`, scope
   `fieldguide.operations.backup|restore`, module base path `/v1/operations`.
   State-changing admin routes требуют `Idempotency-Key`; restore также
   `X-Bunker-Confirm-Module: fieldguide`. Миграции объявлять только с
   `bunker.module.migrations/v1`, точной target revision и `reversible: true`.

Права пользователя выдаются через Core module scopes. Обычный пользователь
не получает их автоматически; `fieldguide.read`, `fieldguide.process`,
`fieldguide.edit`, `fieldguide.delete` и `fieldguide.export` должны назначаться
явно. Module endpoint без валидного caller token отказывает в доступе.

### Прямой экспорт журнала

При заданном абсолютном `FIELDGUIDE_OBSERVATION_DB` в приватном каталоге
процесса модуль обслуживает `GET /v1/observations/export`. Без настройки
маршрут выключен. Требуются подписанный bearer token и scope
`fieldguide.export`; ZIP строится только по `sub`. Владельца или другие
параметры нельзя передавать через URL или тело запроса.

Успешный ответ: `application/zip`, вложение `fieldguide-journal.zip`,
`Cache-Control: no-store, private`. Одновременно обслуживается один
экспорт; занятость дает `503`, превышение лимита архива дает `413`.
Это прямой тестируемый маршрут модуля, не Core view/tool и не публичный
endpoint. Прохождение через Core и остальные маршруты журнала не входят
в этот этап.

## Граница с Geo и DataClerk

FieldGuide не читает их базы и не получает их signing keys. Пользовательский
orchestrator или Console вызывает Geo/DataClerk через их собственные Core
маршруты и, если пользователь это разрешил, передает FieldGuide только
ограниченные регион/координату либо ссылку на результат. Текущий token для
`fieldguide` имеет audience `fieldguide` и не может служить пропуском в Geo
или DataClerk. Прямые вызовы между модулями от имени пользователя отложены
до отдельного протокола делегирования; отсутствие соседних модулей не должно
ломать локальный справочник.

`geo_context` проектирует выбранный регион из `POST /v1/tools/list_regions`
и заголовок с одной выбранной точкой из `GET /v1/tracks/{track_id}`.
Обе операции Geo требуют `geo.read` по
[закрепленному manifest Geo](https://github.com/karpizin/bunker-module-geo/blob/fd7ea433000176d8919bec4d2af07ad60e2cd9d3/module.yaml).
Для трека доверенный оркестратор
выбирает точку из того же проверенного ответа и передает только ID и
выбранную точку, не массив трека. Он передает субъекты независимо
проверенных вызовов Geo и FieldGuide, а не ID из аргументов пользователя.
FieldGuide требует совпадение субъектов и явное согласие. Нет данных,
согласия или валидного ответа - нет Geo-контекста, базовый режим сохраняется.
Код региона FieldGuide берется только из явно настроенного соответствия
Geo ID. Внутри модуля можно привязать этот минимум к наблюдению того же
владельца и отозвать привязку. HTTP-экспорт по умолчанию не включает
местоположение. Вызовы оркестратора и редактирование привязки через
HTTP/Core еще не подключены.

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
