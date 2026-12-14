# Roblox Studio: локальный паркур

В Loomis Desktop войдите в подтверждённый аккаунт, затем откройте **Игры → Создать игру → Roblox Studio**. Выберите модель и опишите 3D-обби. Loomis сохранит редактируемый `parkour.rbxlx` без публикации. Для запроса к модели нужен интернет. На Windows кнопку **Открыть в Roblox Studio** можно использовать для выбранной сборки; если редактор не найден, укажите его в разделе **Файлы игры и редактор**. Игровой прогон запускается кнопкой **Play** уже в Studio.

Ранее собранную игру Godot можно открыть из **Мои игры**, выбрать её ревизию и нажать **Экспорт для Roblox Studio**. Экспорт читает сохранённый GameSpec, а не текущие правки сцены в Godot, и не изменяет исходную версию. Модель и редакторы для самого экспорта не нужны.

Из терминала можно собрать `parkour.rbxlx` из проверенного GameSpec без модели. Loomis не связывает аккаунты с Roblox, не запускает игровой Luau-скрипт и ничего не публикует. Подготовка файла не гарантирует, что Roblox Studio или её сетевые сервисы доступны в вашей сети.

## Собрать

В PowerShell из корня репозитория:

```powershell
$revision = python -B -X utf8 -m worker.gamedev build-roblox `
    --spec '.\docs\examples\godot-parkour.json' `
    --output-root (Join-Path $HOME 'Loomis-games')
if ($LASTEXITCODE -ne 0) { throw 'Loomis не собрал место Roblox' }
$place = Join-Path $revision 'parkour.rbxlx'
$place
```

Команда сохраняет ревизию в `<output-root>/roblox/<game_id>/rev-…` и печатает её путь. 2D-схема превращается в 3D-трассу: 20 пикселей исходника равны одному stud, высота пересчитывается вверх. В месте есть площадки для прыжков, старт, чекпоинт, финиш и зоны падения. Правила чекпоинта и финиша написаны в одном фиксированном Luau-скрипте; ТЗ и модель не могут подменить его.

Можно взять JSON из любой прежней сборки Loomis: `source/game-spec.json` вместе с соседними материалами. Измените координаты в своей копии JSON или возьмите обновлённый `GameSpec` из локального генератора Loomis. Затем экспортируйте снова с тем же `game_id`. Новая ревизия не перезапишет предыдущую. Правки, внесённые вручную в Studio, не переносятся в исходный JSON автоматически.

При наличии PNG и WAV Loomis проверяет их и копирует в `source/`. Они **не подключаются** как текстура или звук внутри Roblox-места: в файле нет ссылок на облачные ассеты, а экспорт не загружает материалы в Roblox.

## Открыть и проверить в Studio

Выберите в установленном Roblox Studio **File → Open from File** и укажите `parkour.rbxlx`. Альтернатива для пути к уже установленному редактору: `RobloxStudio.exe --task EditFile --localPlaceFile "<полный путь к parkour.rbxlx>"`. [Командная строка Roblox Studio](https://create.roblox.com/docs/studio/cli) · [Файлы мест](https://create.roblox.com/docs/projects/place-files)

В локальной сессии **Play** дойдите до средней платформы **CHECKPOINT**. Должно появиться сообщение **Checkpoint saved**, а `Stage` в списке игроков должен смениться с 0 на 1. Упадите в просвет: персонаж должен возродиться на средней платформе, а не на **START**. На финише должно появиться **Course complete!**, а `Stage` вырасти до 2. Сессия не закрывается автоматически: можно двигаться дальше. Падение после финиша возвращает на ту же среднюю платформу и сохраняет `Stage = 2` до конца сессии. Без чекпоинта финиш не засчитывается. Чтобы оставить игру на ПК, сохраняйте её через **Save to File**, а не через публикацию.

Само Studio может требовать вход, сеть или обновление. Сборка файла без VPN не означает, что Loomis может снять ограничение платформы. [Настройка Roblox Studio](https://create.roblox.com/docs/studio/setup)

## Что проверено

Структура `.rbxlx` проверяется через [формат Roblox XML v4, реализованный в rbx-dom](https://dom.rojo.space/xml.html). Rojo 7.7.1 разобрал экспорт через `syncback` и собрал обратно управляемые объекты и сценарий. Тест Luau с подставными объектами проверяет подсказки, чекпоинт через [Player.RespawnLocation](https://create.roblox.com/docs/reference/engine/classes/Player#RespawnLocation), падение, возрождение до и после финиша, независимость игроков и условие финиша. Это **не** запуск игрового движка. Изменённый образец в настоящем Studio не запускался; в файле результата `playtest` остаётся `not_run`.

Локальный прогон тестов:

```powershell
python -B -m pytest -q -p no:cacheprovider --noconftest tests/test_roblox_game_pipeline.py
```

Независимые проверки Rojo/Luau используют уже доступные `rojo` (с `syncback`) и `luau` либо пути в `LOOMIS_TEST_ROJO` и `LOOMIS_TEST_LUAU`. Без этих инструментов соответствующие тесты пропускаются. Они не входят в зависимости экспортера.

## English quick start

Run `python -B -m worker.gamedev build-roblox --spec docs/examples/godot-parkour.json --output-root <local-folder>` from the Loomis source checkout. Open `parkour.rbxlx` inside the returned revision directory in Roblox Studio. The export needs no Roblox account or network; Studio itself can still require sign-in or connectivity. PNG/WAV materials are kept as source files, not uploaded or embedded.

This command does not publish the place. Rojo deserialization, Luau compilation, and rule tests with stubs passed; Studio play and avatar physics were not tested.
