# Выпуск APK и CI

Обязательные правила, версии, подпись и критерии завершения — [AGENTS.md](../AGENTS.md).
Команды локальных сборок и тестов — [README](../README.md#сборка).

## Процедура

1. Проверить рабочую ветку, состав изменений и отсутствие релиза с выбранной версией
   на `https://github.com/jappiy/BodroMusic/releases/tag/vX.Y.Z`.
2. Обновить версию в `app/build.gradle.kts` и раздел `## [X.Y.Z] - ГГГГ-ММ-ДД` в CHANGELOG.
   Содержимое Unreleased перенести в раздел версии; Unreleased оставить пустым.
   Для изменений сервера добавить пользовательский пункт «Сервис загрузок X.Y.Z: …».
3. Закоммитить относящиеся к заданию изменения; стиль сообщения:
   `app X.Y.Z / bodrod A.B.C: краткое описание` (без bodrod, если он не менялся). Пуш рабочей ветки.
4. Дождаться CI: `bash .claude/skills/release/gh.sh wait android.yml`.
   Логи сбоя: `bash .claude/skills/release/gh.sh logs <run_id>`.
5. После зелёного CI: `bash scripts/dispatch-release.sh X.Y.Z` (успех — HTTP 204).
   Дождаться: `bash .claude/skills/release/gh.sh wait release.yml`.
6. Проверить наличие обоих APK и скачать: `bash .claude/skills/release/gh.sh fetch X.Y.Z`.
   Workflow проверяет отпечаток подписи; скачанные файлы находятся в `dist/`.
7. Записать ссылку, версии и результаты в историю задания и HANDOFF; закоммитить и отправить документацию.

Команды выполняются из корня репозитория. `gh.sh` — действующий технический помощник GitHub API;
его расположение в `.claude/` не делает архивные инструкции актуальными.
Длительные ожидания запускать поддерживаемым текущей средой способом, сохраняя контроль результата.
Release создаёт тег сам; версии 0.x — pre-release, описание берётся из CHANGELOG.

## Параметры CI

- [android.yml](../.github/workflows/android.yml): сборка APK, unit-тесты, lint, затем эмулятор.
- APK собираются до старта эмулятора: раннер 8 ГБ RAM / 2 ядра KVM, образ ATD
  (`api-level: 33`, `target: aosp_atd`, `pixel_4`, 2 ядра, 3 ГБ), Gradle тестов `--no-daemon -Xmx2g`.
- Free disk space удаляет .NET/GHC/Boost; `$AGENT_TOOLSDIRECTORY` содержит JDK и должен сохраняться.
- `concurrency: cancel-in-progress` отменяет предыдущий прогон той же ветки при новом пуше.
- [release.yml](../.github/workflows/release.yml) технически поддерживает событие тега;
  рабочий способ запуска определён в AGENTS.md — workflow_dispatch.
- [server.yml](../.github/workflows/server.yml): pytest, ruff, образ CI; установка NAS — по [DEPLOY](DEPLOY.md).
