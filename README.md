# SR HD Mods Aggregator

Пайплайн агрегации модов Space Rangers HD: скачивает бинари модов с Google Drive,
декомпилирует `.scr` в исходники RSON, складывает мелкие исходники в этот репозиторий,
а код и ассеты — content-addressed чанками на **Hugging Face**. Генерирует **дескрипторы**
модов и **каталог** для лаунчера. Может обновляться **сам в облаке** (GitHub Actions) без
включённого ПК. Источники сгруппированы по **лагерям** (camps): `redux` и `universe`
(плюс `shared`).

Связанные репозитории: декомпилятор `rson-decompiler`, лаунчер игрока `sr-mods-launcher`.

## Структура

```
mods.config.json          конфиг: units + camps + asset_policy (ведётся вручную)
pipeline/aggregate.py     пайплайн (декомпиляция, манифесты, HF, дескрипторы)
pipeline/notify.py        Telegram-уведомления автообновления (UTF-8)
update_base.bat           локальный прогон тяжёлого юнита (redux_base) по уведомлению
state/lock.json           идемпотентность: remote_sig каждого юнита
state/asset_index.json    карта блобов: sha256 -> {chunk, size}; чанк -> {url, store, kind, group}
state/packs.json          тиры юнитов: base / fix (+fix_parent) / mod / assets (для совместимости)
state/manual_pending.json  тяжёлые юниты, ждущие локального прогона
state/cloud_summary.json   сводка облачного прогона (для Telegram-итога)
state/content_check.json   находки проверки содержимого по юнитам (последняя проверка каждого)
state/failures.log        сбои юнитов за прогон (не коммитится; читает notify.py)
descriptors/<camp>/<unit>/<modid>.json   дескриптор каждого (источник, мод)
descriptors/catalog.json  каталог: мод -> варианты (из разных паков) + дефолт
mods/<camp>/<unit>/
    meta.json             версия, дата, источник, sha256, счётчики
    rson/<Script>/*.rson  декомпилированные исходники (+ Lang.txt)
    code/<...>            мелкие файлы verbatim (.scr, CFG, txt — по asset_policy)
    code.manifest.json    код: путь -> {sha256, size}
    assets.manifest.json  большие файлы: путь -> {sha256, size}
.github/workflows/        автообновление в облаке (см. docs/CI_AUTOUPDATE.md)
cache/ dist/ _extract/ _rson_tmp/ _*chunks/   рабочие каталоги (в .gitignore)
```

В git коммитятся **только мелкие исходники/конфиги/манифесты/дескрипторы**. Байты кода и
ассетов не коммитятся — они лежат на Hugging Face (см. ниже).

## Хранение (Hugging Face, content-addressed)

И код, и ассеты адресуются по `sha256` (дедуп: одинаковый файл хранится один раз) и пакуются
в zip-чанки **по модам** (`mod_key`), которые заливаются в публичный датасет HF
(`asset_store.hf_repo`, напр. `Artyudin/sr-mods-assets`).

- `state/asset_index.json` — единая карта: `blobs[sha] = {chunk, size}`;
  `chunks[имя] = {url, store:"hf", kind:"asset"|"code", group:<mod_key>, blob_count}`.
- Заливка папки чанков юнита — **одним коммитом** через `_hf_put_folder` (subprocess + таймаут
  420с + повторы при сбоях; с продолжением после обрыва). Обязательно `HF_HUB_DISABLE_XET=1` (Xet-бэкенд из РФ = 403).
- Токен HF — только через env `HF_TOKEN` (в git/конфиг не пишется).

Лаунчер собирает мод/пак так: по `code.manifest`+`assets.manifest` берёт нужные sha, по
`asset_index` находит чанк и `url`, качает, извлекает запись `<sha256>`, кладёт по пути.

## Дескрипторы и совместимость (для лаунчера)

- `--descriptors` строит на каждый **(источник, мод)** самоописываемый `descriptors/.../<id>.json`
  (мета из `ModuleInfo.txt`, отфильтрованные манифесты, `depends`/`conflicts`, `version`=хэш,
  `chunk_index_url`) и `catalog.json` (группировка по логическому id с вариантами из разных
  паков). Заодно пишет `state/packs.json` — тир каждого юнита: **base** (пак с `Rangers.exe`),
  **fix** (+`fix_parent`), **mod**, **assets**; `update_required` для base/fix.
- Лаунчер по этим данным разбирает зависимости набора, показывает конфликты и проверяет
  совместимость (одна база, фиксы к родителю, сейвы при смене базы).

## Автообновление в облаке (без ПК)

GitHub Actions (`.github/workflows/`, подробно — `docs/CI_AUTOUPDATE.md`):

- **`sync-descriptors`** — при пуше манифестов/индекса пересобирает дескрипторы + публикует
  индекс на HF.
- **`auto-update`** — ежедневный (cron 03:00 UTC) инкрементальный прогон: находит изменения
  на GDrive по `remote_sig`, качает/декомпилирует только изменённые, заливает на HF,
  пересобирает дескрипторы, пушит. Шлёт **Telegram-итог**: обновлённые паки, юниты и шаги со
  сбоем, находки проверки содержимого. Не прошёл push в master — прогон красный.
- **Проверка содержимого** (только отчёт, файлы авторов не правим): `CacheData.dat` и
  `Main.dat` в `CFG` каждого обработанного юнита — `cache-wrong-kind` (CacheData упакован
  ключом Main.dat) и `dat-unreadable` (не датник игры); движок такие файлы считает пустыми.
  Уже разложенные юниты — `python pipeline/aggregate.py --check-content [--only <юнит>]`.
- **Тяжёлые юниты** (`manual:true`, напр. `redux_base` ~12 ГБ — не влезает в раннер): облако их
  не качает, только проверяет изменения и шлёт **Telegram-уведомление**; обновляешь локально через
  **`update_base.bat`**.

Секреты (Settings → Secrets → Actions): `REPO_PAT`, `HF_TOKEN`, `RCLONE_CONF`,
`TG_BOT_TOKEN`, `TG_CHAT_ID`.

## Конфиг (`mods.config.json`)

```jsonc
{
  "decompiler_run_py": "../rson_decompiler/run.py",
  "github": { "repo": "owner/repo" },
  "asset_store": { "type": "hf", "hf_repo": "Artyudin/sr-mods-assets", "public": true },
  "rclone": { "remote": "gdrive" },          // OAuth-remote для shared/метаданных
  "asset_policy": {
    "code_ext": [".scr", ".rson", ".txt", ".cfg", ".dat", ".bat", ".ini"],
    "code_max_bytes": 2097152,                // код = ext в code_ext И размер <= лимита
    "chunk_max_mb": 512
  },
  "camps": { "redux": {...}, "universe": {...} },
  "excluded_mods": ["Reflection/RefUtilities"], // опц.: снятые с распространения моды
  "units": [
    {
      "name": "redux_base_installer",  // слаг -> путь в репозитории (ASCII)
      "camp": "redux",                 // redux | universe | shared
      "display_name": "Universe Redux — установщик",
      "role": "pack",                  // pack | mod | fixes | assets
      "load_order": 10,
      "gdrive": "https://drive.google.com/file/d/<ID>",
      "url": "https://…/x.zip",        // вместо gdrive: прямая ссылка на архив (только kind=file)
      "github_release": "https://github.com/<owner>/<repo>/releases/tag/<tag>", // вместо gdrive
      "assets": ["Universe_Redux_1.7.0.exe", "Universe_Redux_1.7.0-*.bin"], // файлы релиза
      "assets_exclude": ["*Fixes*"],   // опц.: эти файлы релиза НЕ брать (сильнее assets)
      "kind": "file",                  // file | folder
      "enabled": true,
      "manual": true,                  // опц.: тяжёлый — в облаке только проверка изменений и уведомление
      "fix_parent": "...",             // опц. (для fixes): родительский пак
      "include": ["*For_Redux*"],      // опц. (kind=folder): брать ТОЛЬКО эти архивы
      "exclude": ["ZelDomiksOld*"],    // опц. (kind=folder): эти архивы НЕ брать
      "access": "shared",              // опц.: "shared" -> скачивание через rclone
      "addon": true,                   // опц.: пак по выбору со своими файлами игры
      "drop_depends": true             // опц.: зависимости мода не писать в каталог (см. ниже)
    }
  ]
}
```

**Universe Mercs (Whisky)** — отдельная запись `author_packs.universe_mercs` в конфиге и каталоге.
Лаунчер напрямую скачивает [опись автора](https://github.com/Whisky20/universe-mercs/blob/main/manifest.txt)
и архивы у Whisky для личной установки. Лицензия 1.1 требует письменного разрешения на перепубликацию.
В сборки, git и HF файлы не попадают. Ночной прогон не опрашивает Whisky.
Начиная с v0.31.0 лаунчер при проверке обновлений получает опись из ветки `main`
и при обновлении запрашивает у автора только ZIP с изменёнными или недостающими файлами.
Для выхода новой версии с тем же составом из четырёх модов обновлять каталог не требуется.

**Разовая выкладка** — юнит с пустым `"gdrive": ""`: автор прислал архив один раз, постоянной
ссылки нет (так 15.10.2026 добавили `solar`). Облако такой юнит пропускает; обновляют его локально:
положить архив в `cache/<name>.<ext>` и прогнать
`--only <name> --force` → `--assets --only <name>` → `--code-track` → `--descriptors` →
`--publish-index` → commit/push. `manual: true` у такого юнита обязателен: его описи пишет
только локальный прогон (живая распаковка с датами автора). Когда у автора появляется
постоянная раздача, юниту ставят ссылку и `kind`, а `manual` снимают — дальше его ведёт ночной
прогон. Первый облачный прогон пересоберёт юнит сам: отпечаток раздачи не совпадёт с хэшем
прежнего архива в локе. Так 16.10.2026 стало с `solar` (папка автора на GDrive).

**Прямая ссылка** — юнит с `"url"` вместо `"gdrive"`: один архив по обычной HTTP-ссылке, например
последний релиз на GitHub (`https://github.com/<owner>/<repo>/releases/latest/download/<архив>.zip` —
GitHub сам ведёт её на новый релиз, если имя архива в релизах одно). Отпечатка без скачивания у такой
ссылки нет: облако качает архив каждый прогон и сравнивает sha256 с локом — годится для небольших
архивов. Так подключены моды [YartMods](https://github.com/ArtYudin89/YartMods): один архив юнитами в
сборках Redux и Universe (`yartmods_redux`, `yartmods_universe`), с `addon` — чтобы мод не ставился вместе
со сборкой целиком — и `drop_depends`.

**Релиз GitHub** — юнит с `"github_release"` (страница релиза по постоянному тегу) и масками
`"assets"` (имена файлов релиза, fnmatch без учёта регистра; `assets_exclude` сильнее). Так с
27.11.2026 раздаются Redux, Reflection и Community Mods (`cheniska/Space-Rangers-Mods`, теги
`redux`, `reflection`, `community`): тег у сборника один, файлы в релизе сменяются с версией.
Отпечаток без скачивания — имена, размеры и sha256 файлов из API релиза, как у папки GDrive;
скачанный файл сверяется с ними же (3 попытки). `kind: "file"` — под маски должен подойти ровно
один файл (архив или установщик), `kind: "folder"` — все подошедшие файлы кладутся в
`cache/<name>.folder` (установщик Inno с томами `.bin`). В облаке запросы к API идут с токеном
задания (`GH_API_TOKEN`), локально — без него (60 запросов в час хватает).

С `"overlay": true` архивы распаковываются в одно дерево в порядке масок `assets`.
По первой маске нужен ровно один архив, по каждой следующей — не более одного.
Если необязательного архива нет, слой пропускается. Поздние слои заменяют одноимённые файлы.
Режим `"overlay": "latest"` требует ровно один файл для первого (базового) слоя, а для каждого дополнительного слоя выбирает один самый свежий файл по дате выкладки (`updated_at`/`created_at`, при равенстве — по естественной сортировке имени); остальные версии дополнительных слоёв считаются покрытыми при проверке «ничьих» файлов.

Маски закрепляют версию (`Universe_Redux_1.7.0…`), чтобы фиксы старой версии не легли на новую базу.
Поэтому каждый прогон без `--only` сверяет релизы со всеми юнитами: файл, который не берёт ни один
включённый юнит (вышла новая версия или фиксы под неё), попадает в сводку ❌ в Telegram — тогда
поправить маски или включить юнит фиксов. Известные лишние файлы (фиксы прошлой версии) —
`"github_release_ignore": {"<owner>/<repo>@<tag>": ["маска", …]}` на верхнем уровне конфига.

**`drop_depends: true`** — зависимости мода (`Dependence` из `ModuleInfo.txt`) не попадают в дескриптор и
каталог. Нужен, когда один архив лежит юнитами в нескольких сборках: лаунчер 0.28.0 ставит зависимости из
сборки выбранного варианта мода, а вариант мода, добавленного поиском, берёт по `default_source` — игроку
Universe приехал бы UtilityFunctionsPack из Redux поверх своего. Игра зависимость всё равно требует, и
лаунчер включает её по `ModuleInfo.txt` с диска; её файлы есть в базе каждой сборки.

**`addon: true`** — пак по выбору (лаунчер с 0.28.0): в установку сборки и быстрый старт не
входит, а его файлы игры (у `solar` — свой `Rangers.exe` и загрузчик XenoNative) лаунчер кладёт
поверх движка и исправлений сборки. В `state/packs.json` у такого пака `addon` и
`touches_game_root`.

`include`/`exclude` — glob-маски по имени архива, применяются к архивам-братьям в
раздаче-папке. `include` нужен, когда в одной папке лежат варианты пака под разные базы
(`Solyanka…For_Redux` vs `…For_Original`) — без фильтра оба слились бы в один юнит.
`exclude` — когда рядом с обычными модами лежит АЛЬТЕРНАТИВНАЯ версия одного из них: её
выносят во второй юнит поверх той же раздачи (`zelmods` + `zelmods_old`), чтобы у игрока
был **выбор версии** в лаунчере, а не молчаливое схлопывание в одну. Именно `exclude`, а не
перечисление остальных через `include`: новый архив, добавленный автором раздачи, продолжит
ехать в основной юнит, а не выпадет из каталога. `exclude` сильнее `include`.

**`excluded_mods`** — общий список путей модов относительно `Mods/` (без учёта регистра).
Он действует во всех юнитах: перед обработкой убираются сохранённые файлы, записи манифестов
и неиспользуемые исходники RSON, даже если архив автора не изменился. Новые распаковки
фильтруются до проверки содержимого и декомпиляции. Сравнивается путь папки целиком:
исключение `Expansion/ExpRangers` сохраняет поддерживаемый `Reflection/RefRangers`,
в котором скрипт по-прежнему называется `Mod_ExpRangers.scr`.

Список по SR-109 согласован в переписке с Chenis_ka 10.11.2026: сняты с распространения
11 устаревших модов; `RefMightyNPC` из запроса фактически называется `RefMightyNPCs`.
Старые архивы HF удаляются отдельно после проверки, что их блобы не нужны действующим модам.

## Запуск

```bash
python pipeline/aggregate.py --commit          # прогон по включённым юнитам + git commit
python pipeline/aggregate.py --only drkles_mod # один юнит (даже если enabled:false)
python pipeline/aggregate.py --camp redux      # только лагерь
python pipeline/aggregate.py --cloud --commit  # облачный режим (manual-юниты — только проверка изменений)
python pipeline/aggregate.py --no-download     # из cache/ (без скачивания)
python pipeline/aggregate.py --force           # игнорировать lock

# Хранение на HF (нужен env HF_TOKEN):
python pipeline/aggregate.py --assets --fetch --lean   # ассеты изменённых юнитов -> HF
python pipeline/aggregate.py --code-track              # код по модам -> HF
python pipeline/aggregate.py --publish-index           # залить asset_index.json на HF
python pipeline/aggregate.py --regroup                 # перегруппировать ассеты по модам

# Дескрипторы/каталог/packs (декомпилятор не нужен — работает и в облаке):
python pipeline/aggregate.py --descriptors

python pipeline/probe_access.py                # карта доступности GDrive-ссылок
```

## Зависимости

- Python 3.9+, `gdown` (публичный GDrive), `requests`, `huggingface_hub`
- `rclone` (OAuth-remote `gdrive`) — для `access:shared` и метаданных skip-if-unchanged
- 7-Zip — для `.rar`/`.7z`; innounp (J. Rathlev, MIT) — для Inno Setup до 7.1.1: в репозитории
  его нет, закреплённую версию (`INNOUNP_*` в `pipeline/aggregate.py`) пайплайн сам скачивает
  в `tools/innounp/` и сверяет по sha256
- `gh` CLI — для git-операций/секретов

## Идемпотентность

Перед скачиванием пайплайн запрашивает у Google Drive **отпечаток источника без загрузки**
и сравнивает с `state/lock.json` (`remote_sig`): файл — `sha256Checksum` через Drive API;
папка — `rclone lsjson -R --hash`. Не изменился — **не скачивается вообще** (секунды вместо
сотен МБ). Откат при недоступном rclone — скачать и сравнить `sha256`. HF-заливка дедуплицирует
по `asset_index.json`: повторный прогон не перезаливает уже загруженные блобы.

## Лицензия

Код пайплайна — **GNU GPL v3 или новее**, полный текст в [LICENSE](LICENSE).
Copyright (C) 2026 ArtYudin89.

Лицензия покрывает **только мой код**: `pipeline/`, `tools/` (кроме скопированных
сторонних утилит), скрипты сборки и формат дескрипторов. Она **не покрывает**:

- **сами моды** в `mods/` и ассеты на Hugging Face — они принадлежат своим авторам и
  лежат здесь как зеркало ради воспроизводимости каталога; условия распространения
  спрашивайте у авторов модов;
- **ресурсы игры** — принадлежат правообладателям, в репозитории их нет и быть не должно;
- **сторонние утилиты**, которые пайплайн скачивает сам (innounp в `tools/innounp/`), — под своими лицензиями.

Пак `shared/solar` раздаётся так, как его собрал автор, и включает загрузчик XenoNativeLoader
(`dsound.dll`, `XenoCore.dll`, `XenoNative.ini`, `XenoNative\`) из
[Xenomorphchyma/XenoMods](https://github.com/Xenomorphchyma/XenoMods), лицензия
[PolyForm Noncommercial 1.0.0](https://polyformproject.org/licenses/noncommercial/1.0.0)
— только некоммерческое использование. Текст условий — в
[third_party/XenoNative/LICENSE.txt](third_party/XenoNative/LICENSE.txt) (копия `LICENSE`
из XenoMods), строки Required Notice из него:

```text
Required Notice: Copyright 2026 Xenomorphchyma.

Required Notice: This license applies only to copyright and other rights owned
or licensable by Xenomorphchyma. Space Rangers HD game assets, materials based
on the game, and third-party contributions remain subject to the rights and
terms of their respective owners.
```

## Поддержать

USDT и прочие способы — в [DONATE.md](DONATE.md). Проект бесплатный, донат ни на что не влияет.
