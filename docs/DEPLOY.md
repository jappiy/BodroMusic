# Установка bodrod и анализатора на сервер (NAS)

**Правило с 2026-10-23: образы `bodrod` и `bodro-analyzer` собираются на NAS из локальной папки.
Новые образы из GHCR (`ghcr.io/jappiy/...:<хеш>`) на сервер не ставятся, хеши коммитов в YAML не пишутся.**

## Схема

| Что | Где |
| --- | --- |
| Код на ПК (источник) | `C:\Projects\BodroMusic\server`, `C:\Projects\BodroMusic\analyzer` |
| Код на NAS (из него сборка) | `\\192.168.1.113\docker\bodrod\src\server`, `...\src\analyzer` (= `/volume1/docker/bodrod/src/...`) |
| Как собирается | `server/Dockerfile.nas`, `analyzer/Dockerfile.nas`: база + код из папки, **интернет не нужен** |
| База (зависимости) | `ghcr.io/jappiy/bodromusic-server:9f5de2f`, `ghcr.io/jappiy/bodromusic-analyzer:0016967` — уже лежат на NAS, не удалять |
| Итоговые образы | `bodrod:local`, `bodro-analyzer:local` — тег всегда один |
| Проект Container Manager | `bodrod`, путь `/volume1/docker/bodrod` |

Обычный `Dockerfile` на NAS собрать нельзя: из сети NAS недоступны `deb.debian.org` и PyPI (CDN Fastly). Он остаётся для CI.

В YAML проекта `bodrod` (уже стоит):

```yaml
  bodrod:
    image: bodrod:local
    pull_policy: build
    build:
      context: /volume1/docker/bodrod/src/server
      dockerfile: Dockerfile.nas
  bodro-analyzer:
    image: bodro-analyzer:local
    pull_policy: build
    build:
      context: /volume1/docker/bodrod/src/analyzer
      dockerfile: Dockerfile.nas
```

## Как обновить (только код)

1. Скопировать код на NAS (PowerShell, по одной команде; не кликать мышкой в окно — консоль встанет на паузу):

   ```
   robocopy C:\Projects\BodroMusic\server \\192.168.1.113\docker\bodrod\src\server /MIR /XD tests __pycache__ .pytest_cache .ruff_cache .venv
   robocopy C:\Projects\BodroMusic\analyzer \\192.168.1.113\docker\bodrod\src\analyzer /MIR /XD tests __pycache__ .pytest_cache .ruff_cache .venv
   ```

   Анализатор 0.3.0+: перед копированием один раз скачать дополнительные модели в `analyzer\models`
   (`powershell -File C:\Projects\BodroMusic\analyzer\fetch-models.ps1`) — `Dockerfile.nas` кладёт их в образ.

   Если менялся только `server/`, вторую команду можно пропустить.
2. Container Manager → Проект → `bodrod` → «Действие → Остановить».
3. «Действие → Создать» — пересобирает `:local` из папки (секунды) и поднимает контейнеры. В терминале должно быть `Exit Code: 0`.
4. Container Manager → Образ: если появились строки с тегом `<none>` (прошлая сборка) — выделить и удалить **только их**.
   Кнопку «Удалить неиспользуемые образы» не нажимать: она снимет базовые образы, и сборка перестанет работать.

## Если изменился `requirements.txt` (или системные пакеты в `Dockerfile`)

Сборка остановится с сообщением «requirements.txt изменился: нужна новая база», а проект к этому моменту уже остановлен.
Поэтому при изменении зависимостей сначала готовят базу, потом обновляют:

1. CI соберёт образ как обычно. На NAS один раз скачать новую базу: Container Manager → Реестр → `ghcr.io/jappiy/bodromusic-server`
   (или `-analyzer`) → нужный тег.
2. Поменять строку `FROM` в `server/Dockerfile.nas` (`analyzer/Dockerfile.nas`) на новый тег, скопировать код (шаг 1 выше), «Остановить» → «Создать».
3. Удалить старую базу в «Образ». На NAS всегда одна база на сервис.

## Чего не делать

- **Не перезапускать пакет Container Manager** ради обновления: это обрывает пересоздание контейнеров, они остаются с временными
  именами вида `e261fa7cefc6_bodrod`, DSM пишет «No such container», контейнеры не останавливаются.
- Не писать в YAML `image: ghcr.io/jappiy/...:<хеш>` и не скачивать образ на каждый коммит.
- Не править `docker-compose.yml` на диске: Container Manager хранит YAML у себя. Менять через «Конфигурации YAML»
  (при остановленном проекте) или API `SYNO.Docker.Project` (`method=update`).

## Документация

В файле задания и в `docs/INFRA.md` вместо тега образа GHCR записывать версию bodrod / анализатора, дату установки
и тег базы, если она менялась.

## Octo

Octo устанавливается отдельным проектом `octo` из [server/octo.compose.yml](../server/octo.compose.yml).
Зафиксирован upstream `2026.11.15`, commit `274a2e703977e6718a99fac3a33225e2f0334e6d`:
[исходники релиза](https://github.com/winters27/octo/tree/2026.11.15).
Образ Octo — `ghcr.io/winters27/octo:2026.11.15`; правило локальных сборок bodrod/анализатора сохраняется.

- Папка проекта: `/volume1/docker/octo`; постоянные данные: `config/`, пользователь `1027:100`.
- `secrets.env` содержит только `LastFm__ApiKey=<существующий ключ>`; не включать в git или отчёты.
  Служебный `octo-init` на уже используемом `alpine:3.20` выставляет права: каталоги 700, файл секрета 600.
- Внешняя сеть — существующая `bodromusic_default`, upstream — `http://navidrome:4533`.
  Порт 8080 доступен только в Docker-сети; публикации порта, reverse proxy и подключения медиатеки нет.
- Отключены загрузки по звезде/воспроизведению, Prefetch, LibraryActions, отдельные станции, каталоги и миксы.
  Ключи и адреса Lidarr/slskd не передаются; SpotiFLAC отключён. Источники радио — Last.fm и LB Radio,
  который не требует персональных плейлистов; YouTubeMusic и SoundsAlike отключены, дополнительные сервисы не нужны.
- Создать проект в Container Manager из подготовленного файла и запустить. Сам пакет Container Manager не перезапускать.

Для bodrod добавить `OCTO_URL=http://octo:8080`,
`OCTO_CREDENTIALS_FILE=/octo-secrets/users.json` и отдельный том
`/volume1/docker/bodrod/secrets/octo:/octo-secrets` (запись только в этот каталог секретов).
Общий `/secrets` остаётся read-only. Скопировать код `server/` и пересобрать проект bodrod штатным способом выше.

При первом обращении каждого пользователя к bodrod его уже проверенная пара Subsonic token/salt сохраняется
в указанном файле с правами 600 и используется только под этим пользователем. Это секрет, эквивалентный доступу
к аккаунту: не включать в общие бэкапы, не показывать в логах. Пароль не сохраняется. Без файла работают только
учётные данные в памяти до перезапуска; после отказа авторизации требуется новое обращение из приложения.
Octo не получает вызовов `stream`, `download`, `star`, `scrobble` или feedback от интеграции.

Проверка: состояние контейнера и журнал старта; из сети bodrod — Subsonic ping и getSimilarSongs2
с отдельной тестовой учёткой; в `/api/v1/reco/engine` — состояние источника, время и число кандидатов.
Без личной авторизации или семян у пользователя рекомендации не появляются — это не заменяется общим профилем.
Откат: выключить Octo в существующем экране рекомендаций, остановить проект octo; другие источники продолжают работу.
