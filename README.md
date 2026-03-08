# ELRS LoRa Detector GUI for GNU Radio + RTL-SDR V3

Графический детектор LoRa/ELRS-подобных преамбул для **GNU Radio** и **RTL-SDR Blog V3**.

Проект ориентирован на Windows + Radioconda и умеет:
- сканировать диапазоны и пресеты (включая `fcc915`)
- показывать **спектр** и **водопад**
- вести **CSV-лог детекций**
- сохранять IQ-фрагменты событий
- отдельно сохранять **только преамбулу** в `.cfile`
- по желанию сохранять преамбулу в `.wav`
- создавать `.txt` и `.json` метафайлы
- открывать последнюю преамбулу в **Inspectrum**

## Что это такое

Это **детектор присутствия LoRa/ELRS-подобных сигналов**, а не полный декодер ELRS.
RTL-SDR V3 не может одновременно наблюдать весь широкий диапазон 900–1050 МГц, поэтому здесь используется **сканирование (sweep)** по частотным окнам.

## Структура репозитория

```text
.
├── elrs_lora_detector_gui_v4_2_2.py   # основной GUI-скрипт
├── launch_windows.bat                 # запуск из папки репозитория
├── install_radioconda_packages.bat    # установка пакетов через conda-forge
├── environment.yml                    # пример окружения conda
├── requirements.txt                   # python-зависимости/подсказки
├── .gitignore
├── LICENSE
└── README.md
```

## Требования

- Windows 10/11
- Radioconda или другой conda-дистрибутив с GNU Radio
- RTL-SDR Blog V3 / совместимый RTL2832U
- Установленные пакеты:
  - `gnuradio`
  - `gnuradio-osmosdr`
  - `inspectrum`
  - `numpy`
  - `pyqt`

## Быстрый старт

### 1. Установите пакеты в Radioconda

Откройте **Radioconda Prompt** или PowerShell и выполните:

```powershell
conda install -c conda-forge gnuradio gnuradio-osmosdr inspectrum numpy pyqt
```

### 2. Клонируйте репозиторий или распакуйте архив

```powershell
git clone https://github.com/<your-name>/elrs-lora-detector-gui.git
cd elrs-lora-detector-gui
```

### 3. Запуск

Запуск через BAT-файл:

```powershell
.\launch_windows.bat
```

Или напрямую через Python:

```powershell
python .\elrs_lora_detector_gui_v4_2_2.py --preset fcc915 --gain 35 --rate 2e6 --out-dir .\elrs_captures --save-preamble-only --preamble-symbols 6
```

## Рекомендуемые параметры

Базовый вариант:

```powershell
python .\elrs_lora_detector_gui_v4_2_2.py --preset fcc915 --gain 35 --rate 2e6 --out-dir .\elrs_captures --save-preamble-only --preamble-symbols 6
```

Полезные параметры:
- `--preset fcc915` — удобный старт для 902–928 МГц
- `--gain 35` — типичное рабочее значение для RTL-SDR
- `--rate 2e6` — устойчивый sample rate для RTL-SDR V3
- `--save-preamble-only` — сохранять отдельный файл только с преамбулой
- `--preamble-symbols 4|6|8` — длина сохраняемой преамбулы
- `--out-dir .\elrs_captures` — папка с записями

## Что сохраняется при срабатывании

В папке `elrs_captures` создаются:
- `detections.csv`
- IQ-файлы событий `*.cfile`
- метафайлы `*.txt` и `*.json`
- если включено — отдельные preamble-only файлы:
  - `*_preamble.cfile`
  - `*_preamble.wav`
  - `*_preamble.txt`
  - `*_preamble.json`

## GitHub: как залить

### Вариант через сайт GitHub

1. Создайте новый пустой репозиторий.
2. Загрузите все файлы из этой папки.
3. Убедитесь, что `README.md` отображается на главной странице репозитория.

### Вариант через Git

```powershell
git init
git add .
git commit -m "Initial commit"
git branch -M main
git remote add origin https://github.com/<your-name>/elrs-lora-detector-gui.git
git push -u origin main
```

## Ограничения

- Это **детектор**, а не гарантированный декодер пакетов ELRS.
- Из-за ограничений полосы RTL-SDR применяется sweep, поэтому часть hopping-событий может быть пропущена.
- Для лучшей вероятности обнаружения используйте узкие пресеты/диапазоны вместо полного wideband sweep.

## Лицензия

MIT. См. файл `LICENSE`.
