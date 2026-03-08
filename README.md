# ELRS LoRa Detector GUI v5.4.2

GNU Radio GUI-приложение для поиска ELRS/LoRa-подобных сигналов с поддержкой:
- RTL-SDR V3 Pro
- PlutoSDR
- записи IQ-фрагментов
- записи отдельной преамбулы
- CSV/TXT/JSON метаданных
- автоматического подтверждения LoRa вторым этапом анализа
- всплывающих баннеров подтверждения
- счётчиков всех и подтверждённых срабатываний
- выбора папки сохранения прямо из GUI

## Что нового в v5.4.2

По сравнению с предыдущей собранной версией:
- добавлен счётчик **Истинных** срабатываний рядом с общим числом
- добавлена кнопка **Выбрать папку сохранения**
- выбранная папка сразу применяется к IQ, CSV, TXT/JSON и папке `preambles`
- обновлён BAT-файл запуска под `v5.4.2`

## Основные файлы

- `elrs_lora_detector_gui_v5_4_2.py` — основной GUI-скрипт
- `lora_auto_confirm_v2.py` — helper-скрипт второй проверки LoRa
- `launch_windows.bat` — запуск в Windows / Radioconda

## Быстрый запуск

```powershell
cd $env:USERPROFILE\Downloads
& "C:\Users\pryde\radioconda\python.exe" .\elrs_lora_detector_gui_v5_4_2.py --save-preamble-only --preamble-symbols 6 --confirm-script .\lora_auto_confirm_v2.py
```

## Загрузка на GitHub

1. Создайте новый репозиторий на GitHub или откройте существующий.
2. Загрузите содержимое этой папки через **Add file → Upload files**.
3. Для обновления версии используйте commit message вроде `Update to v5.4.2`.
4. При желании создайте GitHub Release с тегом `v5.4.2`.

## Замечание

Подтверждение LoRa во второй стадии сейчас выполнено через helper-скрипт и более строгую эвристику. Это подготовленный каркас для дальнейшей интеграции `gr-lora_sdr`.
