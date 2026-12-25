# 🤖 python-dedic-telegram-bot

[![Python](https://img.shields.io/badge/Python-3.10%2B-blue?logo=python&logoColor=white)](https://www.python.org/)
[![aiogram](https://img.shields.io/badge/aiogram-3.x-2CA5E0?logo=telegram&logoColor=white)](https://docs.aiogram.dev/)
[![SQLite](https://img.shields.io/badge/Database-SQLite-003B57?logo=sqlite&logoColor=white)](https://www.sqlite.org/)
[![APScheduler](https://img.shields.io/badge/Scheduler-APScheduler-orange)](https://apscheduler.readthedocs.io/)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

Telegram-бот на Python для управления базой дедиков: загрузка из файла, выдача пользователям, админ-панель и автоматические отложенные рассылки.

---

## ✨ Возможности

- 📥 **Загрузка из файла** — импорт записей из `dedics.txt` в базу SQLite с защитой от дублей.
- 🗄 **SQLite + миграции** — автоматическая инициализация и обновление структуры БД при запуске.
- 📤 **Выдача материалов** — отправка текста и изображений (`sendMessage` / `sendPhoto`).
- 🕒 **Планировщик рассылок** — фоновый `APScheduler`, проверяющий запланированные рассылки каждую минуту.
- 🛠 **Админ-панель** — управление записями и отслеживание состояния базы.
- ⚙️ **Конфигурация через `.env`** — токен и ID администраторов не хранятся в коде.

---

## 🛠 Стек технологий

| Компонент | Технология |
| :--- | :--- |
| Язык | Python 3.10+ |
| Telegram API | aiogram 3.x |
| База данных | SQLite |
| Планировщик задач | APScheduler |
| Конфигурация | python-dotenv |

---

## 🚀 Быстрый старт

### 1. Клонирование репозитория
```bash
git clone https://github.com/YOUR_USERNAME/python-dedic-telegram-bot.git
cd python-dedic-telegram-bot
