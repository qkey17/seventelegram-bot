# Изолированные зонды редактора 7TG

Проверки рассчитаны на Python с зависимостями 7TG, FFmpeg/FFprobe в PATH и папку артефактов вне Git. Запускайте из корня репозитория. Для импорта модулей проекта укажите корень в PYTHONPATH.

~~~powershell
$env:PYTHONPATH = (Get-Location).Path
python experiments/emoji-editor-research/protocol_probe.py
python experiments/emoji-editor-research/media_probe.py experiments/artifacts/emoji-editor-research/synthetic
python experiments/emoji-editor-research/browser_probe.py <browser.exe> experiments/artifacts/emoji-editor-research/synthetic experiments/artifacts/sources experiments/artifacts/emoji-editor-research/browser-result.json
~~~

`protocol_probe.py` использует PTB и HTTPX MockTransport с неразрешимым адресом заглушки. Он моделирует потерю ответа после применения, отличающиеся идентификаторы загрузки и опубликованного файла, 429, восстановление журнала SQLite и неожиданный порядок. Встроенная проверка `initData` использует вымышленный ключ и тестовые поля. Это проверка алгоритма на синтетике.

`media_probe.py` создаёт синтетические формы, конвертирует один GIF существующим ядром, проверяет побайтовый перенос валидных статичного WebP и VP9 WebM и подтверждает, что исключённый элемент не прочитан. Негативные ZIP создаются в памяти и только индексируются.

`browser_probe.py` запускает отдельный временный профиль Chrome или Firefox и loopback-страницу. Нужны собственные синтетические файлы из предыдущего зонда и публичные `shto-4x.webp` и `shto-4x.avif` в папке источников. Штатные источники доступны через CDN по ID `01G6REDHHR00068806HB3KD81P`, SHA-256 фиксируются в результате. Зонд запрашивает только анимацию и постер одного публичного Dance. Chrome и Firefox закрываются после проверки. Проверки браузера не обращаются к Telegram.

Живая проверка описана в итоговом отчёте. Для её повторения нужен отдельный согласованный бот и личное подтверждение владельца. Секрет и локальные данные владельца хранятся отдельно.
