# rip_quest — перенесённый архив

Содержимое архива `rip_quest (1).zip` из репозитория [bporoke-ai/rakbbot](https://github.com/bporoke-ai/rakbbot), распакованное без изменений (288 файлов, побайтно совпадают с архивом).

| Каталог | Что внутри | Где запускается |
| --- | --- | --- |
| `BlackRussia-Bypass/` | relay SA-MP ↔ Black Russia на Python (`relay/`, `core/`, `br_side/`, `samp_side/`), скрипт обучения `scripts/`, desktop-панель `bot_gui.pyw` (PyQt6) | Windows |
| `RakSamp_plain/` | клиент и сервер RakSAMP на C++ (MSVC, `RakSAMP_2008.sln`, `build_msvc.bat`), готовый `raksamp_plain_gui_v4.exe`, шаблон `RakSAMPClient.xml` | Windows |

## Как это подключено к RakBot

Пост-сюжетная цепочка запускается из `slava/post_story.py` (функция `dyadya_slava_rek`). Её вызывает `slava_worker.py` сразу после подтверждённой выплаты этапа 30 — когда сессия сюжета уже закрыта.

Функция повторяет запуск из `bot_gui.pyw`:

1. пишет временный `relay.ini` и `RakSAMPClient.xml` (ник, пароль, прокси, локальный порт);
2. запускает `BlackRussia-Bypass/main.py` с окружением квестовой цепочки (`RAWT_QUEST_AUTO=1`, `RAWT_BANK_AUTO=1`);
3. запускает `RakSamp_plain/raksamp_plain_gui_v4.exe` и отправляет в его окно `/questchain`;
4. ждёт завершения (лимит `RAKBOT_POST_STORY_TIMEOUT`, по умолчанию 3600 с) и останавливает оба процесса.

Ограничения:

- шаг работает только на Windows: клиент управляется через WinAPI. На Linux-хосте функция пишет причину пропуска и ничего не запускает;
- отключить шаг можно переменной `RAKBOT_POST_STORY=0`;
- C++-проект здесь не собирается и не проверяется: нужен MSVC, а `.sln` рассчитан на Visual Studio 2008;
- Python-часть архива запускается отдельным процессом с рабочим каталогом `BlackRussia-Bypass/`, поэтому её пакеты `br_side`, `samp_side`, `core` не смешиваются с одноимёнными пакетами RakBot.

Исходные файлы не правились. Изменения касаются только `slava/post_story.py`, `slava_worker.py` и `tests/test_post_story.py`.
