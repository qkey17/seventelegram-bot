# Эксперименты с конвертацией

Для повторения регрессии этапа 2 используйте python experiments/stage2_regression.py. Скрипт берёт сохранённые исходники и манифест из experiments/artifacts/, проверяет SHA-256 и записывает новые результаты в experiments/stage2-artifacts/. Опции --sample, --output и --no-gallery позволяют выполнить ограниченный независимый прогон. [Методика этапа 2](../docs/converter.md).

Запускайте из корня проекта с Python 3.12+ и FFmpeg, ffprobe, webpmux и ImageMagick в PATH. FFmpeg и ffprobe должны поддерживать VP9 через libvpx. Контрольный запуск выполнен на Windows с Python 3.13.18, FFmpeg 2026-02-26, ffprobe 9.1, webpmux 1.6.0 и ImageMagick 7.1.2-37. Полный снимок версий Python-пакетов находится в requirements-lock.txt.

~~~shell
python -m pip install -r experiments/requirements-lock.txt
python -m unittest discover -s tests -v
python experiments/fetch_samples.py --inventory-only
python experiments/fetch_samples.py
python experiments/live_7tv_check.py
python experiments/benchmark.py
python experiments/compare_profiles.py
python experiments/gallery.py
~~~

При повторении из ZIP данные 7TV можно брать из включённых файлов. Проверьте SHA-256 по samples-manifest.json. Для проверки актуальной выдачи CDN запустите fetch_samples.py. 7TV может менять доступность и содержимое файлов. benchmark.py перезаписывает результаты в выбранном каталоге, а --sample запускает выбранный поднабор. Для поднабора используйте отдельную копию каталога с манифестом и sources/.

В experiments/artifacts/ находятся JSON/CSV с результатами, манифест и метаданные набора, исходные файлы, сконвертированные копии и gallery/index.html. Галерея открывается локально и не требует сети. Синхронные кадры также доступны в отдельных PNG, а для анимаций приложены полосы APNG на светлом и тёмном фоне. APNG превью может быстро двигаться.

## Схема сравнения

Baseline вызывает фактический convert_webp_to_webm из converter/converter.py с исходником, который выбирает текущая логика. Три статических и восемь анимированных эмоута отобраны из двух заданных адресов. Включены широкая геометрия, прозрачность, разные интервалы кадров, анимации до трёх секунд и длиннее трёх секунд, а также тяжёлые источники. Это целевая выборка, а не статистически случайная.

Референс для статики — CDN PNG 4x, для анимации — CDN WebP 4x. Обе ветки приводят его к 100×100 с вписыванием и Lanczos с премультипликацией в линейном цвете. Это рабочий эталон для сравнения с производными файлами 7TV. Он не раскрывает качество оригинального файла автора. Нулевая ошибка у lossless linear WebP ожидаема, поскольку применён тот же ресайз.

Статические варианты включают PNG, lossless WebP, WebP q85 и альтернативный ресайз. Анимационные варианты используют композицию кадров Pillow, исходные интервалы, выбор кадров по центрам временных интервалов, максимум 30 кадров/с и до 3000 мс, вписывание и VP9 с альфой. Fixed32 проверяет один CRF. Adaptive64 и Adaptive 250 используют одну сетку CRF 18/26/34/42/52 при бюджетах 65 536 и 250 000 байт. Они сначала сохраняют максимальную частоту. Снижение частоты до 24/20/15 предусмотрено кодом для случаев, когда сетка не проходит бюджет. На этих данных оно не потребовалось. Для файлов длиннее 3 с сравниваются первые 3 с. На коротких клипах решётка старается сохранить точную длительность.

Скрипт compare_profiles.py дополняет основной прогон шестью проверками. adaptive_native использует точную исходную частоту на трёх клипах с равными промежутками кадров и частотой до 30 FPS. adaptive_avif повторяет профиль Adaptive 250 c AVIF 4x. Этот скрипт также измеряет ZIP_STORED и ZIP_DEFLATED на кандидатах из основной выборки. Данные хранятся в profile-comparisons.csv и profile-comparisons.json.

MAE считается по шкале 0–255 на объединении видимых областей на двух фонах. Альфа измеряется отдельно, IoU вычисляется на маске с alpha ≥ 128. RGB MAE в общей полупрозрачной или непрозрачной области помогает сравнить цвет, но не является метрикой восприятия. Для анимации ссылки между кадрами задаются временем, а при раннем конце образец удерживается на последнем кадре. Ошибка длительности хранится отдельно. Значение unique_frames различает побайтно декодированные кадры и может учитывать шум квантования.

Проверка WebM опирается на ffprobe и фактическое декодирование libvpx-vp9 в RGBA. local_constraints отражает локальную проверку контейнера, размеров, потоков, веса, продолжительности, частоты и наличия альфы для ожидаемо прозрачного результата. Бесшовность цикла и подтверждение Telegram этим флагом не проверяются. Одна колонка bytes выражена в байтах, галерея использует КиБ.

Каждый вариант запускается однократно в отдельном процессе. wall_ms включает запуск Python и дочерних инструментов, но исключает сетевую загрузку и финальную проверку. peak_tree_rss_mib и peak_fs_bytes — максимумы по периодическим замерам, короткие пики могли быть пропущены. RSS суммирует рабочие наборы процессов и может дважды учитывать общие страницы. Дисковый замер исключает входной файл. Эти значения подходят для сравнения методов на данном компьютере, а не для гарантии ёмкости сервера.

## Квалификация на Oracle

На временной копии 7TG установите бинарные колёса из `experiments/requirements-lock.txt` в отдельный venv. Из review ZIP извлеките перечисленные в `stage61_oracle.py` исходники в `experiments/artifacts/sources`. Учётной записи нужен согласованный доступ к действующему общему файлу. Корневой временный каталог должен быть приватным, с закрытым доступом для других пользователей. Убедитесь, что нет конфликтующей тяжёлой нагрузки, а тест имеет 350 МиБ доступной RAM и 2 ГиБ диска. Для каждого этапа используйте новый ограниченный scope.

~~~bash
cd "$work/project"
export TMPDIR="$work" PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
unset TELEGRAM_BOT_TOKEN
for phase in shared private benchmark core; do
  systemd-run --user --scope --quiet -p RuntimeMaxSec=150s \
    -p CPUQuota=100% -p CPUWeight=25 -p MemoryHigh=192M -p MemoryMax=256M \
    -p MemorySwapMax=0 -p TasksMax=48 nice -n 5 \
    "$work/venv/bin/python" experiments/stage61_oracle.py "$phase" "$work" || break
done
~~~

`shared` проверяет действующий файл независимым процессом. `private` запускает 15 проверок, включая SIGKILL с приватными файлами. `core` повторяет регрессию ядра. Живой слот удерживается на один тест, затем освобождается с общей паузой. На Oracle дополнительно использовался внешний контроль MemAvailable с остановкой только своей тестовой cgroup при аварийном пороге 175 МиБ.

`benchmark` запускает штатный планировщик с локальным источником, семью конвертациями и верификацией результата. Он измеряет wall time, CPU родителя и собранных потомков через getrusage, суммарный RSS дерева, логический диск scratch с локальной входной копией, минимальный MemAvailable, memory.peak и события cgroup. Опрос целился в 25 мс между сэмплами, фактическая частота зависит от планирования CPU. RSS может дважды учитывать общие страницы и пропускать короткие пики. memory.peak включает также файловый кэш и заряд ядра под cgroup. Штатные 139 байт маркера spool исключены из остатка файлов заданий. Замер не использует сетевую доставку и не включает нагрузку MP4 от TCD. [Исходные измерения](stage61-measurements.json).

## Сравнение SHTO на этапе 6.3.1a

Извлеките review ZIP. Папка `experiments/artifacts/sources` содержит выбранные публичные оригиналы, `experiments/stage2-artifacts/converted` содержит старые WebM этого сравнения. В `review/baseline-867640e` приложен минимальный автономный код исходного замера. Для повторов используйте одинаковые версии Python, FFmpeg и libvpx.

~~~shell
python -m pip install -r experiments/requirements.txt
python experiments/stage631a_quality.py experiments/artifacts/sources experiments/stage2-artifacts/converted experiments/artifacts/stage631a-recheck
python experiments/stage631a_pipeline.py experiments/artifacts/sources review/baseline-867640e experiments/artifacts/stage631a-recheck/pipeline
~~~

Первый скрипт сравнивает кодирование по одному подготовленному RGB-источнику, измеряет отдельный проход через BT.709 4:2:0 и строит сравнительную страницу, APNG и синхронные кадры на двух фонах. Файл `shto/prepared.rgba` содержит 55 последовательно записанных кадров 100×100, RGBA8, по 40 000 байт на кадр при 20 FPS. Второй скрипт дважды запускает обе версии ядра и записывает SHA-256, попытки, wall time, RSS и размер рабочих файлов. Результат этапа находится в `experiments/artifacts/stage631a`.

Адресный Linux-прогон использует реальное чтение 7TV и CDN, один штатный вызов планировщика и существующий общий слот. Запускайте в приватном пустом каталоге с доступом к этому слоту под ограниченной cgroup. Перед повторением на Oracle согласуйте тестовое окно. Используйте отдельные каталоги для сравнений и удалите только свои после завершения процесса.

~~~bash
export PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
systemd-run --user --scope --quiet -p RuntimeMaxSec=75s -p CPUQuota=100% \
  -p CPUWeight=25 -p MemoryHigh=192M -p MemoryMax=256M -p MemorySwapMax=0 -p TasksMax=48 \
  /path/to/venv/bin/python experiments/stage631a_oracle.py /path/to/checkout /path/to/empty-work
~~~

Для адресной пробы fallback допускается добавить `--timeout 5.4` к команде изолированного теста. Опция относится только к экземпляру теста. Результат зависит от скорости хоста и текущей нагрузки. [Отчёт](../docs/stage-6.3.1a-report.txt).

## Предел видеоэмодзи на этапе 6.3.1b

В review ZIP вложены фиксированные исходники, исходный конвертер a45013a и итоговые измерения. Следующие команды используют FFmpeg и FFprobe из PATH. Экспериментальные Profile 1 требуют новой сборки с поддержкой yuva444p и gbrap в libvpx. На других сборках вывод экспериментального профиля может отсутствовать.

~~~shell
python experiments/stage631b_quality.py experiments/artifacts/sources experiments/artifacts/stage631b-recheck
python experiments/stage631b_quality.py experiments/artifacts/sources experiments/artifacts/stage631b-recheck/dance-fallback --dance-fallback
python experiments/stage631b_quality.py experiments/artifacts/sources experiments/artifacts/stage631b-recheck/dance-filter --dance-filter
python experiments/stage631b_pipeline.py experiments/artifacts/sources review/baseline-a45013a experiments/artifacts/stage631b-recheck/pipeline
python experiments/stage631b_pipeline.py experiments/artifacts/sources review/baseline-a45013a experiments/artifacts/stage631b-recheck/pipeline --panels-only --legacy review/reference/dance-previous.webm
~~~

Матрицы измеряют размер, время кодирования, альфу и ошибку относительно основной сетки. Сравнение конвейеров дополнительно измеряет RSS и промежуточные файлы. Ручные файлы в `review/import` предназначены для импорта после согласования. [Методика совместимости](../docs/telegram-video-emoji.md), [отчёт](../docs/stage-6.3.1b-report.txt).

## Сравнение цветовых профилей на этапе 6.3.1c

~~~shell
python experiments/stage631b_quality.py experiments/artifacts/sources experiments/artifacts/stage631c-recheck --compare-profiles
python experiments/stage631b_pipeline.py experiments/artifacts/sources . experiments/artifacts/stage631c-recheck/pipeline --adaptive-comparison
python experiments/stage631b_pipeline.py experiments/artifacts/sources . experiments/artifacts/stage631c-recheck/pipeline --adaptive-comparison --panels-only
~~~

Для матрицы нужна сборка libvpx с поддержкой VP9 с альфой в Profile 1. Сравнение конвейеров запускает изолированные процессы с одинаковым набором инструментов и заданным потолком 65 000 байт. На целевой Ubuntu с подготовленной парой бинарников `stage631c_slot.py` проверяет их дескрипторы в ограниченном scope. Сценарии SIGKILL используют отдельные файлы блокировки. `stage631a_oracle.py --bundled` проверяет выбранный комплект на живых источниках по тому же рабочему профилю. [Отчёт этапа](../docs/stage-6.3.1c-report.txt).
