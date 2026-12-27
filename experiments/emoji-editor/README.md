# Проверки локального редактора 7TG

Из корня проекта:

~~~text
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m unittest discover -s tests -p "test_editor*.py" -v
node --test experiments/emoji-editor/model_zip.test.mjs
python experiments/emoji-editor/browser_fixtures.py experiments/artifacts/emoji-editor-stage3/fixtures
~~~

## Публикация и Mini App

Актуальная интеграционная проверка запускает loopback HTTPS с временной SQLite, тестовым каталогом 7TV и FakeTelegram. Используйте новый каталог на каждый прогон. Нужны Chrome, Node.js, OpenSSL, FFmpeg, FFprobe и установленные зависимости проекта. Пример для PowerShell из корня проекта

~~~powershell
$run = Join-Path experiments/artifacts ([guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $run
openssl req -x509 -newkey rsa:2048 -nodes -keyout "$run/browser-key.pem" -out "$run/browser-cert.pem" -days 1 -subj "/CN=localhost"
npm install --prefix "$run/tools" --no-save playwright@1.62.1
python -B -m experiments.emoji-editor.publication_browser_fixture $run --port 18748 --check "C:\Program Files\Google\Chrome\Application\chrome.exe" "$run/tools/node_modules/playwright"
~~~

Сертификат не устанавливается в систему. Режим --check запускает и останавливает сервер, создаёт фикстуры и проверяет адресатов тестового адаптера. Потеря ответа confirm, чтение чужого задания и повтор имени намеренно дают ERR_FAILED, 404 и 409. Проверка ожидает один confirm после потери ответа, продолжение после закрытия вкладки, два отдельных набора и по одному сообщению владельцам. Подготовка локальных WebP и WebM идёт через реальный планировщик.

Для отчёта копировать только скриншоты desktop-*, mobile-*, mini-*, narrow-grid.png и browser-results.json. Остальной каталог содержит временные ключи, тестовые сеансы и состояние. Не включать его в review. Скрипты browser_check.cjs, preview_browser_check.cjs и firefox_check.cjs относятся к интерфейсу до упрощения и не служат приёмкой текущей версии.

Реальные пробы live_publish.py и qualify_oracle.py с действием live требуют отдельного разрешения и явного параметра --name с основой короткого имени. Не использовать рабочий токен.

`live_publish.py` создаёт один смешанный тестовый набор для ранее подтверждённого владельца отдельного бота, возобновляет работу исполнителя после перезапуска, затем проверяет отправку результата в личный чат и отсутствие повторной штатной доставки. Он проверяет занятость имени независимо от регистра через getStickerSet. Для нового разрешённого прогона нужны новый каталог состояния и свободное имя. Существующий результат допускается проверять чтением, не создавая новый набор. Итоги интеграционной приёмки и дополнительная Linux-проба приведены в [отчёте](../../docs/editor-integration-acceptance-2026-12-28.md).

## Квалификация на Oracle

Подготовительный процесс, изоляция, стоп-условия и ручная матрица описаны в [проверочном выпуске](../../docs/emoji-editor-oracle.md). Пробы `qualify_oracle smoke` и `qualify_oracle verify` предназначены для согласованного стенда. `live` — единственное действие, создающее реальный тестовый набор. Оно использует фиксированный идентификатор снимка и отдельно согласуется. Метрики читаются через `oracle_metrics.py`; `summarize_oracle.py` суммирует окно без перехода между cgroup. `oracle_audit.py` собирает только агрегаты и имена служб. Приватные credentials, исходный адрес туннеля и полный журнал SQLite не помещаются в пакет ревью.
