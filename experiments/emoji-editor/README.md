# Проверки локального редактора 7TG

Из корня проекта:

~~~text
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m unittest discover -s tests -p "test_editor*.py" -v
node --test experiments/emoji-editor/model_zip.test.mjs
python experiments/emoji-editor/browser_fixtures.py experiments/artifacts/emoji-editor-stage3/fixtures
~~~

Запустите `python -m editor.server` в отдельном терминале. Установите Playwright Core для проверки Chromium. Последний аргумент Chromium указывает на установленный модуль.

~~~text
npm install --prefix experiments/artifacts/emoji-editor-stage3/browser-tools --no-save playwright-core@1.58.2
node experiments/emoji-editor/browser_check.cjs http://127.0.0.1:8754/ experiments/artifacts/emoji-editor-stage3 <chrome.exe> experiments/artifacts/emoji-editor-stage3/browser-tools/node_modules/playwright-core
node experiments/emoji-editor/firefox_check.cjs http://127.0.0.1:8754/ experiments/artifacts/emoji-editor-stage3 <firefox.exe>
python -m experiments.emoji-editor.verify_exports experiments/artifacts/emoji-editor-stage3
~~~

Запускайте браузеры последовательно. Редактор допускает одну подготовку элемента одновременно. Автоматизация работает с отдельными браузерными профилями. Firefox использует встроенный WebDriver BiDi. Размеры обоих окон 1440×900 и 390×844.

Chromium проверяет синтетические 583 элемента, локальный импорт, частичный ZIP, отказ опасным ZIP, переоткрытие результата и кэш. Переменная среды `EDITOR_LIVE_7TV=1` включает дополнительную живую пробу через штатные GraphQL и CDN. Из публичного набора выбираются два элемента, ещё один берётся из локальной папки. Остальные элементы сохраняются в манифесте как исключённые. `verify_exports` проверяет физические записи ZIP, порядок, SHA-256, соответствие профилю, байты оригиналов и повторного экспорта.

Тесты подготовки в Linux читают `ffmpeg` и `ffprobe` из PATH и создают приватные файлы v2. Для повторения прогона под cgroup с установленными Python-зависимостями и закреплённой компактной парой в PATH:

~~~sh
systemd-run --user --wait --pipe --collect \
  -p "WorkingDirectory=$PWD" -E "PATH=$PATH" \
  -p CPUQuota=100% -p MemoryHigh=192M -p MemoryMax=256M -p MemorySwapMax=0 \
  -p TasksMax=48 -p LimitNOFILE=512 \
  python -m unittest discover -s tests -p 'test_editor*.py' -v
~~~

Для браузерных проб Telegram и Oracle не требуются. Примеры анимации уже входят в редактор. Их можно пересобрать командой `python -m experiments.emoji-editor.generate_demo` с FFmpeg и FFprobe из корня.

## Публикация и Mini App

Целевые проверки используют подставной Bot API и реальную SQLite. Локальный HTTPS-стенд добавляет проверку браузерной формы, передачи набора 7TV, подтверждения в личном чате через тестовый адаптер, экспорта ZIP и отправки уже подготовленных файлов.

~~~text
python -m unittest discover -s tests -p test_editor_publication.py -v
~~~

Для отдельного запуска Chromium создайте пустой каталог тестового прогона. Запишите в него временные `browser-cert.pem` и `browser-key.pem` для localhost и запустите два процесса из корня. В браузерной команде последний аргумент указывает на тот же Python.

~~~text
openssl req -x509 -newkey rsa:2048 -nodes -keyout <run>/browser-key.pem -out <run>/browser-cert.pem -days 1 -subj /CN=localhost -addext subjectAltName=DNS:localhost
python -m experiments.emoji-editor.publication_browser_fixture <run>
node experiments/emoji-editor/publication_browser_check.cjs https://localhost:8844 <run> <chrome.exe> <playwright-core> <python>
~~~

Запуск выполняется с синтетическими аккаунтами и подставным Bot API. В защищённые настройки браузера пользователя временный сертификат не устанавливается. Артефакты ключа, подписанные параметры входа и SQLite остаются вне ZIP. Скрипт `live_publish` предназначен для отдельного разрешённого прогона с синтетическими файлами и заранее подтверждённым владельцем выделенного тестового бота. Подробности и эксплуатационные границы приведены в [документе публикации](../../docs/emoji-editor-publication.md).

## Квалификация на Oracle

Подготовительный процесс, изоляция, стоп-условия и ручная матрица описаны в [проверочном выпуске](../../docs/emoji-editor-oracle.md). Пробы `qualify_oracle smoke` и `qualify_oracle verify` предназначены для согласованного стенда. `live` — единственное действие, создающее реальный тестовый набор. Оно использует фиксированный идентификатор снимка и отдельно согласуется. Метрики читаются через `oracle_metrics.py`; `summarize_oracle.py` суммирует окно без перехода между cgroup. `oracle_audit.py` собирает только агрегаты и имена служб. Приватные credentials, исходный адрес туннеля и полный журнал SQLite не помещаются в пакет ревью.

## Адресная проверка превью

`preview_browser_check.cjs` открывает проверочный набор 7TV в Chromium. В первой вкладке он подставляет `before-app.mjs` и `before-media.mjs` из предшествующего выпуска, во второй использует текущие файлы. Положите оба файла в каталог результатов рядом с `fixtures/`. Проверка фиксирует 404 старых постеров, пять восстановленных карточек, переключение анимации 7TV и GIF, кадр WebM, повторное включение исключённого элемента и освобождение Blob URL после прокрутки. Требуется доступ к публичному CDN 7TV.

~~~text
node experiments/emoji-editor/preview_browser_check.cjs http://127.0.0.1:8758/ <output> <chrome.exe> <playwright-core>
~~~
