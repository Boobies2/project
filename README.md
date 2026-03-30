# Инструкция по установке и запуску

## Структура проекта

```
project/
├── app.py                  # Веб-интерфейс (Flask)
├── db_schema.py            # Структура базы данных
├── pb_importer.py          # Парсер Прозрачного бизнеса
├── egrul_pdf_extractor.py  # Извлечение контактов из PDF ЕГРЮЛ
├── hh_search.py            # Поиск вакансий на hh.ru
├── cron_runner.sh          # Скрипт для автозапуска
├── requirements.txt
├── data/
│   ├── egrul/              # PDF файлы ЕГРЮЛ (сюда кладёшь скачанные PDF)
│   └── companies.db        # База данных SQLite (создаётся автоматически)
└── logs/                   # Логи cron
```

## Шаг 1 — Установка Python и зависимостей (Ubuntu/Debian)

```bash
# Обновляем систему
sudo apt update

# Устанавливаем Python и venv (если нет)
sudo apt install python3 python3-pip python3-venv -y

# Переходим в папку проекта
cd /путь/к/папке/project

# Создаём виртуальное окружение
python3 -m venv venv

# Активируем
source venv/bin/activate

# Устанавливаем зависимости
pip install -r requirements.txt
```

## Шаг 2 — Создание папок

```bash
mkdir -p data/egrul logs
```

## Шаг 3 — Инициализация базы данных

```bash
python db_schema.py
```

## Шаг 4 — Запуск веб-интерфейса

```bash
python app.py
```

Откроется: **http://localhost:5000**

Если нужно чтобы был доступен с другого компьютера в сети:
```bash
python app.py  # уже слушает 0.0.0.0:5000
```

## Шаг 5 — Автозапуск через cron (ночью в 3:00)

```bash
# Делаем скрипт исполняемым
chmod +x cron_runner.sh

# Открываем редактор cron
crontab -e

# Добавляем строку (замени /путь/к/project на реальный путь):
0 3 * * * /путь/к/project/cron_runner.sh >> /путь/к/project/logs/cron.log 2>&1
```

## Шаг 6 — Запуск Flask как сервиса (systemd)

Чтобы веб-интерфейс запускался автоматически при старте VM:

```bash
sudo nano /etc/systemd/system/companies.service
```

Вставь содержимое:
```ini
[Unit]
Description=Companies Web App
After=network.target

[Service]
WorkingDirectory=/путь/к/project
ExecStart=/путь/к/project/venv/bin/python app.py
Restart=always
User=твой_пользователь

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable companies
sudo systemctl start companies
```

## Использование

### Кнопки в интерфейсе

| Кнопка | Что делает |
|--------|-----------|
| ▶ Прозрачный бизнес | Скачивает data.xlsx и импортирует компании |
| ▶ Парсер ЕГРЮЛ PDF | Читает PDF из data/egrul/, извлекает контакты |
| ▶ Обновить вакансии HH | Ищет вакансии сисадмин/devops во Владивостоке |
| ⬇ Скачать БД | Скачивает companies.db |
| ⬇ CSV | Скачивает таблицу в CSV |

### PDF файлы ЕГРЮЛ

PDF файлы должны быть в папке `data/egrul/` с именем вида:
```
2543007700_20260320_123944.pdf
```
(ИНН_дата_время.pdf — именно такой формат у файлов с egrul.nalog.ru)

### Поиск

В поле поиска можно вводить ИНН (например `2543007700`) или часть названия компании.

## Частые проблемы

**Chrome не запускается на сервере (нет дисплея):**
```bash
# Установи Xvfb для виртуального дисплея
sudo apt install xvfb -y
# Запускай с виртуальным дисплеем:
export DISPLAY=:99
Xvfb :99 -screen 0 1024x768x24 &
```

**pdfplumber не читает PDF:**
Убедись что PDF не защищён паролем. Файлы с egrul.nalog.ru обычно читаются без проблем.

**Port 5000 занят:**
```bash
python app.py  # можно изменить порт в последней строке app.py: port=5001
```
