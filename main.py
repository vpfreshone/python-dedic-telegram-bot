"""
Telegram-бот для выдачи дедиков (Dedic Telegram Bot).

Функционал:
- Регистрация пользователей и дневные лимиты
- Выдача случайных дедиков из базы SQLite
- Реферальная система (+2 к лимиту за друга)
- Бонус за подписку на канал (+2 к лимиту)
- Приём платежей через CryptoPay (попытки, вся база, донаты)
- Отложенные рассылки через встроенный планировщик (JobQueue)
"""

import asyncio
import json
import logging
import os
import sqlite3
import time
import urllib.parse
import urllib.request
from datetime import datetime

from dotenv import load_dotenv
from telegram import InputFile, KeyboardButton, ReplyKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    JobQueue,
    MessageHandler,
    filters,
)

# Загружаем переменные окружения из файла .env
load_dotenv()

# ==============================================================================
# 1. КОНФИГУРАЦИЯ
# ==============================================================================

# --- Секретные данные (задаются в .env) ---
TOKEN = os.getenv("BOT_TOKEN", "")
CRYPTOBOT_TOKEN = os.getenv("CRYPTOBOT_TOKEN", "")
CHANNEL_ID = int(os.getenv("CHANNEL_ID", "0"))
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

# --- Публичные настройки (можно переопределить в .env) ---
DATABASE_NAME = os.getenv("DB_PATH", "dedics_bot.db")
DEDICS_FILE = os.getenv("DEDICS_FILE", "dedics.txt")
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "@your_support")
NEWS_CHANNEL = os.getenv("NEWS_CHANNEL", "@your_channel")
SERVER_REF_URL = os.getenv("SERVER_REF_URL", "https://example.com/ref")
CHECKER_BOT = os.getenv("CHECKER_BOT", "@your_checker_bot")

# URL изображений для разделов меню
SHOP_IMAGE = os.getenv("SHOP_IMAGE", "https://example.com/shop.png")
RULES_IMAGE = os.getenv("RULES_IMAGE", "https://example.com/rules.png")
STATS_IMAGE = os.getenv("STATS_IMAGE", "https://example.com/stats.png")
INVITE_IMAGE = os.getenv("INVITE_IMAGE", "https://example.com/invite.png")
INFO_IMAGE = os.getenv("INFO_IMAGE", "https://example.com/info.png")


# ==============================================================================
# 2. ЛОГИРОВАНИЕ
# ==============================================================================

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
    handlers=[
        logging.FileHandler("bot_errors.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger(__name__)


# ==============================================================================
# 3. КЛИЕНТ CRYPTO PAY API
# ==============================================================================

class CryptoPay:
    """Простой синхронный клиент для Crypto Pay API (создание и проверка счетов)."""

    def __init__(self, token: str):
        self.token = token
        self.base_url = "https://pay.crypt.bot/api"

    def create_invoice(self, asset: str, amount: float, description: str | None = None):
        """Создаёт счёт на оплату и возвращает объект инвойса или None."""
        url = f"{self.base_url}/createInvoice"
        headers = {
            "Crypto-Pay-API-Token": self.token,
            "Content-Type": "application/x-www-form-urlencoded",
        }
        data = {"asset": asset, "amount": str(amount)}
        if description:
            data["description"] = description

        try:
            encoded_data = urllib.parse.urlencode(data).encode("utf-8")
            req = urllib.request.Request(
                url, data=encoded_data, headers=headers, method="POST"
            )
            with urllib.request.urlopen(req, timeout=10) as response:
                result = json.loads(response.read().decode("utf-8"))
                if result.get("ok"):
                    return result["result"]
                logger.error("Ошибка CryptoPay при создании счёта: %s", result)
                return None
        except Exception as e:
            logger.error("Ошибка сети при создании счёта: %s", e)
            return None

    def check_invoice(self, invoice_id: str):
        """Проверяет статус инвойса по его ID."""
        url = f"{self.base_url}/getInvoices?invoice_ids={invoice_id}"
        headers = {"Crypto-Pay-API-Token": self.token}

        try:
            req = urllib.request.Request(url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=10) as response:
                result = json.loads(response.read().decode("utf-8"))
                if result.get("ok") and result.get("result", {}).get("items"):
                    return result["result"]["items"][0]
                return None
        except Exception as e:
            logger.error("Ошибка сети при проверке счёта: %s", e)
            return None


crypto_pay = CryptoPay(CRYPTOBOT_TOKEN)


# ==============================================================================
# 4. РАБОТА С БАЗОЙ ДАННЫХ (SQLite)
# ==============================================================================

def migrate_db():
    """Актуализирует схему БД: добавляет недостающие столбцы и таблицы."""
    try:
        with sqlite3.connect(DATABASE_NAME) as conn:
            cursor = conn.cursor()

            # --- Таблица users: добавляем новые поля, если их нет ---
            cursor.execute("PRAGMA table_info(users)")
            users_columns = [col[1] for col in cursor.fetchall()]

            migrations_users = {
                "username": "ALTER TABLE users ADD COLUMN username TEXT",
                "joined_date": "ALTER TABLE users ADD COLUMN joined_date TEXT",
                "is_active": "ALTER TABLE users ADD COLUMN is_active BOOLEAN DEFAULT 1",
                "subscribed_bonus": (
                    "ALTER TABLE users ADD COLUMN subscribed_bonus BOOLEAN DEFAULT 0"
                ),
            }
            for col, query in migrations_users.items():
                if col not in users_columns:
                    cursor.execute(query)
                    logger.info("Добавлен столбец %s в таблицу users", col)

            # --- Таблица broadcasts: добавляем photo_path ---
            cursor.execute("PRAGMA table_info(broadcasts)")
            broadcasts_columns = [col[1] for col in cursor.fetchall()]

            if "photo_path" not in broadcasts_columns:
                cursor.execute(
                    "ALTER TABLE broadcasts ADD COLUMN photo_path TEXT"
                )
                logger.info("Добавлен столбец photo_path в таблицу broadcasts")

            # --- Создание таблиц, если их ещё нет ---
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS referrals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    referrer_id INTEGER,
                    referral_id INTEGER,
                    date TEXT
                )
                """
            )

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS payments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    invoice_id TEXT,
                    amount REAL,
                    product_type TEXT,
                    status TEXT DEFAULT 'pending',
                    created_date TEXT,
                    completed_date TEXT
                )
                """
            )

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS broadcasts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_text TEXT NOT NULL,
                    status TEXT DEFAULT 'pending',
                    created_by INTEGER,
                    created_date TEXT,
                    completed_date TEXT,
                    photo_path TEXT
                )
                """
            )

            conn.commit()
        logger.info("Миграция базы данных завершена успешно")
    except sqlite3.Error as e:
        logger.error("Ошибка миграции БД: %s", e)
        raise


def init_db():
    """Инициализирует базу данных при первом запуске и запускает миграции."""
    try:
        logger.info("Инициализация базы данных...")
        with sqlite3.connect(DATABASE_NAME) as conn:
            cursor = conn.cursor()

            # Пользователи
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    daily_limit INTEGER DEFAULT 3,
                    referrals INTEGER DEFAULT 0,
                    last_claim_date TEXT,
                    joined_date TEXT,
                    is_active BOOLEAN DEFAULT 1,
                    subscribed_bonus BOOLEAN DEFAULT 0
                )
                """
            )

            # Дедики
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS dedics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dedic_text TEXT UNIQUE,
                    is_used BOOLEAN DEFAULT FALSE
                )
                """
            )

            # Рефералы
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS referrals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    referrer_id INTEGER,
                    referral_id INTEGER,
                    date TEXT
                )
                """
            )

            # Платежи
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS payments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    invoice_id TEXT,
                    amount REAL,
                    product_type TEXT,
                    status TEXT DEFAULT 'pending',
                    created_date TEXT,
                    completed_date TEXT
                )
                """
            )

            # Рассылки
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS broadcasts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_text TEXT NOT NULL,
                    status TEXT DEFAULT 'pending',
                    created_by INTEGER,
                    created_date TEXT,
                    completed_date TEXT,
                    photo_path TEXT
                )
                """
            )

            conn.commit()
        logger.info("База данных успешно инициализирована")

        # Применяем миграции для старых БД
        migrate_db()
    except sqlite3.Error as e:
        logger.error("Ошибка инициализации БД: %s", e)
        raise


def load_dedics_from_file(filename: str = DEDICS_FILE):
    """
    Загружает дедики из текстового файла в БД.
    Уже существующие записи не дублируются — их статус (is_used) сохраняется.
    Возвращает кортеж (всего записей, доступных записей).
    """
    try:
        logger.info("Попытка загрузки дедиков из файла %s...", filename)

        if not os.path.exists(filename):
            logger.error("Файл %s не найден!", filename)
            return 0, 0

        with sqlite3.connect(DATABASE_NAME) as conn:
            cursor = conn.cursor()

            # Запоминаем существующие записи и их статусы
            cursor.execute("SELECT dedic_text, is_used FROM dedics")
            existing_dedics = {row[0]: row[1] for row in cursor.fetchall()}

            # Читаем новые строки из файла (игнорируя пустые)
            with open(filename, "r", encoding="utf-8") as f:
                new_dedics = [line.strip() for line in f if line.strip()]

            for dedic in new_dedics:
                if dedic in existing_dedics:
                    # Запись уже есть — обновляем, сохраняя статус is_used
                    cursor.execute(
                        "UPDATE dedics SET dedic_text = ? WHERE dedic_text = ?",
                        (dedic, dedic),
                    )
                else:
                    # Новая запись — добавляем как неиспользованную
                    cursor.execute(
                        "INSERT INTO dedics (dedic_text, is_used) VALUES (?, ?)",
                        (dedic, False),
                    )

            conn.commit()

            cursor.execute("SELECT COUNT(*) FROM dedics")
            total = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM dedics WHERE is_used = FALSE")
            available = cursor.fetchone()[0]

        logger.info("Обновлено %s дедиков, доступно: %s", total, available)
        return total, available
    except Exception as e:
        logger.error("Ошибка загрузки дедиков: %s", e)
        return 0, 0


# ==============================================================================
# 5. КЛАВИАТУРЫ
# ==============================================================================

def get_main_keyboard() -> ReplyKeyboardMarkup:
    """Главное меню бота."""
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("🎁 Получить дедик"), KeyboardButton("📊 Моя статистика")],
            [KeyboardButton("📜 Правила"), KeyboardButton("ℹ️ Доп информация")],
            [KeyboardButton("👥 Пригласить друзей"), KeyboardButton("🛒 Покупка")],
        ],
        resize_keyboard=True,
    )


def get_purchase_keyboard() -> ReplyKeyboardMarkup:
    """Меню раздела «Покупка»."""
    keyboard = [
        [KeyboardButton("💰 Пожертвовать"), KeyboardButton("🔑 Купить попытки")],
        [KeyboardButton("📦 Купить всю базу"), KeyboardButton("🖥 Купить сервер")],
        [KeyboardButton("🔙 На главную")],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


def get_info_keyboard() -> ReplyKeyboardMarkup:
    """Клавиатура раздела «Информация»."""
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("📢 Перейти в канал"), KeyboardButton("✅ Проверить подписку")],
            [KeyboardButton("🔙 На главную")],
        ],
        resize_keyboard=True,
    )


def get_donation_keyboard() -> ReplyKeyboardMarkup:
    """Клавиатура выбора суммы доната."""
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("💎 1 USD"), KeyboardButton("💎 3 USD")],
            [KeyboardButton("💎 5 USD"), KeyboardButton("💎 10 USD")],
            [KeyboardButton("🔙 Назад к покупкам")],
        ],
        resize_keyboard=True,
    )


def get_payment_check_keyboard() -> ReplyKeyboardMarkup:
    """Клавиатура для проверки статуса оплаты."""
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("✅ Проверить оплату")],
            [KeyboardButton("🔙 На главную")],
        ],
        resize_keyboard=True,
    )


# ==============================================================================
# 6. ОБРАБОТЧИКИ КОМАНД И КНОПОК
# ==============================================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработчик /start: регистрация пользователя и обработка рефералов."""
    try:
        user_id = update.effective_user.id
        username = update.effective_user.username
        join_date = datetime.now().date().isoformat()

        with sqlite3.connect(DATABASE_NAME) as conn:
            cursor = conn.cursor()

            # Регистрируем нового пользователя (если ещё не зарегистрирован)
            cursor.execute(
                "INSERT OR IGNORE INTO users "
                "(user_id, username, joined_date, is_active, subscribed_bonus) "
                "VALUES (?, ?, ?, ?, ?)",
                (user_id, username, join_date, 1, 0),
            )

            referral_notification = ""

            # Если перешли по реферальной ссылке /start <referrer_id>
            if context.args:
                try:
                    referrer_id = int(context.args[0])
                    if referrer_id != user_id:
                        # Проверяем, не учитывали ли уже этого пользователя
                        cursor.execute(
                            "SELECT * FROM referrals WHERE referral_id = ?",
                            (user_id,),
                        )
                        existing_ref = cursor.fetchone()

                        if not existing_ref:
                            # Начисляем бонус пригласившему: +1 реферал, +2 к лимиту
                            cursor.execute(
                                "UPDATE users SET referrals = referrals + 1, "
                                "daily_limit = daily_limit + 2 WHERE user_id = ?",
                                (referrer_id,),
                            )
                            cursor.execute(
                                "INSERT INTO referrals (referrer_id, referral_id, date) "
                                "VALUES (?, ?, ?)",
                                (referrer_id, user_id, join_date),
                            )

                            referral_notification = (
                                "\n\n🎉 Кто-то присоединился по вашей ссылке! "
                                "Ваш лимит увеличен на +2 дедика!"
                            )

                            # Уведомляем реферера
                            try:
                                await context.bot.send_message(
                                    chat_id=referrer_id,
                                    text=(
                                        f"🎉 По вашей реферальной ссылке присоединился "
                                        f"@{username if username else 'новый пользователь'}! "
                                        f"Ваш дневной лимит увеличен на +2 дедика! 🎊"
                                    ),
                                )
                            except TelegramError as e:
                                logger.error(
                                    "Не удалось отправить уведомление рефереру: %s", e
                                )
                except ValueError:
                    # Аргумент после /start не число — игнорируем
                    pass

            conn.commit()

        welcome_text = f"""
✨ Добро пожаловать, {update.effective_user.first_name}! ✨

Я бот для раздачи дедиков! 🎁

📋 Что я умею:
• 🎁 Выдавать случайные дедики (рабочие и нерабочие — как повезёт!)
• 📊 Показывать вашу статистику
• 👥 Увеличивать лимит за приглашённых друзей
• 🛒 Предлагать дополнительные возможности

🎰 Внимание: дедики выдаются случайным образом, мы не гарантируем их работоспособность! Всё зависит только от удачи! 🍀

{referral_notification}

👇 Выберите действие на клавиатуре:
        """

        await update.message.reply_text(welcome_text, reply_markup=get_main_keyboard())
    except Exception as e:
        logger.error("Ошибка в функции start: %s", e)
        await update.message.reply_text(
            "❌ Произошла ошибка при запуске бота. Попробуйте позже."
        )


async def claim_dedic(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Выдаёт пользователю один случайный неиспользованный дедик."""
    try:
        user_id = update.effective_user.id
        today = datetime.now().date().isoformat()

        with sqlite3.connect(DATABASE_NAME) as conn:
            cursor = conn.cursor()

            # Получаем лимит и дату последнего получения
            cursor.execute(
                "SELECT daily_limit, last_claim_date FROM users WHERE user_id = ?",
                (user_id,),
            )
            user_data = cursor.fetchone()

            if not user_data:
                await update.message.reply_text("❌ Сначала нажмите /start")
                return

            daily_limit, last_claim_date = user_data

            # Если наступил новый день — сбрасываем лимит по формуле: 3 + 2*рефералы
            if last_claim_date != today:
                cursor.execute(
                    "SELECT referrals FROM users WHERE user_id = ?", (user_id,)
                )
                referrals_count = cursor.fetchone()[0]
                new_limit = 3 + referrals_count * 2
                cursor.execute(
                    "UPDATE users SET daily_limit = ?, last_claim_date = ? "
                    "WHERE user_id = ?",
                    (new_limit, today, user_id),
                )
                daily_limit = new_limit
                conn.commit()

            if daily_limit <= 0:
                await update.message.reply_text(
                    "❌ Лимит исчерпан! Попробуйте завтра или пригласите друзей "
                    "для увеличения лимита! 👥"
                )
                return

            # Берём случайный свободный дедик
            cursor.execute(
                "SELECT id, dedic_text FROM dedics WHERE is_used = FALSE "
                "ORDER BY RANDOM() LIMIT 1"
            )
            dedic = cursor.fetchone()

            if not dedic:
                await update.message.reply_text(
                    "❌ К сожалению, дедики закончились! 🫣"
                )
                return

            # Помечаем дедик использованным и списываем попытку
            cursor.execute(
                "UPDATE dedics SET is_used = TRUE WHERE id = ?", (dedic[0],)
            )
            cursor.execute(
                "UPDATE users SET daily_limit = daily_limit - 1 WHERE user_id = ?",
                (user_id,),
            )

            cursor.execute("SELECT COUNT(*) FROM dedics WHERE is_used = FALSE")
            remaining = cursor.fetchone()[0]

            conn.commit()

        server_ad = (
            f"\n\n🔥 Хочешь гарантированно рабочие сервера?\n"
            f"💎 Приобретай качественные и дешёвые RDP/VDS/VPS по моей ссылке:\n"
            f"🌐 {SERVER_REF_URL}\n"
            f"🚀 100% работоспособность, мгновенная активация, техподдержка 24/7!"
        )

        await update.message.reply_text(
            f"🎉 Ваш дедик:\n\n{dedic[1]}\n\n"
            f"📊 Осталось попыток сегодня: {daily_limit - 1}\n"
            f"📦 Всего дедиков осталось: {remaining}\n\n"
            f"🔍 Проверить дедики/сервера можно здесь: {CHECKER_BOT}"
            f"{server_ad}"
        )
    except Exception as e:
        logger.error("Ошибка при получении дедика: %s", e)
        await update.message.reply_text(
            "❌ Произошла ошибка при получении дедика. Попробуйте позже."
        )


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Показывает персональную статистику пользователя."""
    try:
        user_id = update.effective_user.id

        with sqlite3.connect(DATABASE_NAME) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT daily_limit, referrals, joined_date, subscribed_bonus "
                "FROM users WHERE user_id = ?",
                (user_id,),
            )
            data = cursor.fetchone()

            cursor.execute("SELECT COUNT(*) FROM dedics WHERE is_used = FALSE")
            remaining_dedics = cursor.fetchone()[0]

        if data:
            daily_limit, referrals, joined_date, subscribed_bonus = data
            bonus_status = "✅ Получен" if subscribed_bonus else "❌ Не получен"

            await update.message.reply_photo(
                photo=STATS_IMAGE,
                caption=(
                    f"📊 Ваша статистика:\n\n"
                    f"• 🎯 Лимит на сегодня: {daily_limit}\n"
                    f"• 👥 Приглашено друзей: {referrals}\n"
                    f"• 📅 Дата регистрации: {joined_date}\n"
                    f"• 📦 Дедиков осталось: {remaining_dedics}\n"
                    f"• 🎁 Бонус за подписку: {bonus_status}\n\n"
                    f"💡 Пригласите друзей, чтобы увеличить лимит! 👥"
                ),
            )
        else:
            await update.message.reply_text("❌ Сначала нажмите /start")
    except Exception as e:
        logger.error("Ошибка при получении статистики: %s", e)
        await update.message.reply_text(
            "❌ Произошла ошибка при получении статистики. Попробуйте позже."
        )


async def rules(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Показывает правила использования бота."""
    try:
        text = (
            "📜 Правила и условия:\n\n"
            "1. 🎰 Каждый пользователь получает 3 дедика в день бесплатно\n"
            "2. 👥 За каждого приглашённого друга лимит увеличивается на +2\n"
            "3. 🎁 Подпишитесь на наш канал и получите +2 дедика\n"
            "4. 🎁 Дедики выдаются случайным образом\n"
            "5. ⚠️ Есть как рабочие, так и нерабочие дедики — всё зависит от удачи!\n"
            "6. 📅 Лимит обновляется каждый день в 00:00 по МСК\n"
            "7. 🔄 Нельзя передавать дедики другим пользователям\n\n"
            "🎯 Помните: чем больше друзей вы пригласите, тем больше дедиков "
            "сможете получать ежедневно! 👥"
        )
        await update.message.reply_photo(photo=RULES_IMAGE, caption=text)
    except Exception as e:
        logger.error("Ошибка при показе правил: %s", e)
        await update.message.reply_text(
            "❌ Произошла ошибка при показе правил. Попробуйте позже."
        )


async def info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Показывает дополнительную информацию и ссылки."""
    try:
        text = (
            f"ℹ️ Дополнительная информация:\n\n"
            f"• 📧 Поддержка: {ADMIN_USERNAME}\n"
            f"• 📢 Новостной канал: {NEWS_CHANNEL}\n"
            f"• 🎁 Подпишитесь на канал и получите +2 дедика!\n"
            f"• 🐞 Нашли ошибку? Сообщите поддержке!\n"
            f"• 💡 Идеи по улучшению? Мы всегда рады предложениям!\n\n"
            f"🎁 Этот бот создан для бесплатной раздачи дедиков.\n"
            f"📊 Если у вас есть дедики для пополнения базы, свяжитесь с поддержкой!\n\n"
            f"👉 Подписывайтесь на наш канал, чтобы быть в курсе обновлений!"
        )
        await update.message.reply_photo(
            photo=INFO_IMAGE, caption=text, reply_markup=get_info_keyboard()
        )
    except Exception as e:
        logger.error("Ошибка при показе информации: %s", e)
        await update.message.reply_text(
            "❌ Произошла ошибка при показе информации. Попробуйте позже."
        )


async def invite_friends(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Генерирует и показывает реферальную ссылку пользователя."""
    try:
        bot_username = (await context.bot.get_me()).username
        user_id = update.effective_user.id

        text = (
            f"👥 Пригласите друзей и увеличивайте свой лимит!\n\n"
            f"💎 За каждого друга, который присоединится по вашей ссылке, "
            f"вы получите +2 к ежедневному лимиту!\n\n"
            f"📣 Ваша реферальная ссылка:\n"
            f"https://t.me/{bot_username}?start={user_id}\n\n"
            f"✨ Просто отправьте эту ссылку друзьям или разместите у себя в профиле!"
        )
        await update.message.reply_photo(photo=INVITE_IMAGE, caption=text)
    except Exception as e:
        logger.error("Ошибка при показе реферальной ссылки: %s", e)
        await update.message.reply_text(
            "❌ Произошла ошибка при генерации реферальной ссылки. Попробуйте позже."
        )


async def purchase(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Показывает меню раздела «Покупка»."""
    try:
        text = (
            "🛒 Дополнительные возможности:\n\n"
            "• 💰 Пожертвовать — поддержать развитие бота\n"
            "• 🔑 Купить попытки — получить дополнительные попытки сегодня\n"
            "• 📦 Купить всю базу — приобрести все оставшиеся дедики\n"
            "• 🖥 Купить сервер — гарантированно рабочие сервера\n\n"
            "👇 Выберите опцию:"
        )
        await update.message.reply_photo(
            photo=SHOP_IMAGE, caption=text, reply_markup=get_purchase_keyboard()
        )
    except Exception as e:
        logger.error("Ошибка при показе меню покупки: %s", e)
        await update.message.reply_text(
            "❌ Произошла ошибка при открытии меню покупки. Попробуйте позже."
        )


async def show_donation_options(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Показывает кнопки выбора суммы пожертвования."""
    try:
        text = (
            "💰 Пожертвование на развитие бота:\n\n"
            "Выберите сумму пожертвования:"
        )
        await update.message.reply_text(text, reply_markup=get_donation_keyboard())
    except Exception as e:
        logger.error("Ошибка при показе опций пожертвования: %s", e)
        await update.message.reply_text("❌ Произошла ошибка. Попробуйте позже.")


async def buy_server(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Выдаёт рекламную ссылку на покупку серверов."""
    try:
        text = (
            f"🖥 Приобретай качественные и дешёвые сервера!\n\n"
            f"🔥 Гарантированно рабочие RDP/VDS/VPS:\n"
            f"• ⚡ Мгновенная активация\n"
            f"• 🛡️ 100% работоспособность\n"
            f"• 🕒 Техподдержка 24/7\n"
            f"• 💰 Лучшие цены на рынке\n\n"
            f"🌐 Переходи по ссылке: {SERVER_REF_URL}\n\n"
            f"🚀 Нажми на ссылку выше, чтобы перейти в магазин и выбрать сервер!"
        )
        await update.message.reply_text(text)
    except Exception as e:
        logger.error("Ошибка при показе информации о серверах: %s", e)
        await update.message.reply_text("❌ Произошла ошибка. Попробуйте позже.")


async def create_payment(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    amount: float,
    product_type: str,
):
    """Создаёт счёт в CryptoPay и отправляет пользователю ссылку на оплату."""
    try:
        user_id = update.effective_user.id

        invoice = crypto_pay.create_invoice(
            asset="USDT",
            amount=amount,
            description=f"{product_type} за {amount} USD. User ID: {user_id}",
        )

        if invoice:
            with sqlite3.connect(DATABASE_NAME) as conn:
                cursor = conn.cursor()
                created_date = datetime.now().isoformat()
                cursor.execute(
                    "INSERT INTO payments "
                    "(user_id, invoice_id, amount, product_type, created_date) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        user_id,
                        invoice["invoice_id"],
                        amount,
                        product_type,
                        created_date,
                    ),
                )
                conn.commit()

            await update.message.reply_text(
                f"💎 Для оплаты перейдите по ссылке:\n\n"
                f"{invoice['pay_url']}\n\n"
                f"Сумма: {amount} USD\n"
                f"Товар: {product_type}\n\n"
                f"После оплаты нажмите кнопку «✅ Проверить оплату»",
                reply_markup=get_payment_check_keyboard(),
            )
        else:
            await update.message.reply_text(
                "❌ Ошибка при создании счёта. Попробуйте позже."
            )
    except Exception as e:
        logger.error("Ошибка при создании платежа: %s", e)
        await update.message.reply_text(
            "❌ Произошла ошибка при создании платежа. Попробуйте позже."
        )


async def check_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Проверяет последний незавершённый платёж пользователя и выдаёт товар."""
    try:
        user_id = update.effective_user.id

        with sqlite3.connect(DATABASE_NAME) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT invoice_id, amount, product_type FROM payments "
                "WHERE user_id = ? AND status = 'pending' "
                "ORDER BY id DESC LIMIT 1",
                (user_id,),
            )
            payment = cursor.fetchone()

        if not payment:
            await update.message.reply_text(
                "❌ У вас нет активных платежей для проверки."
            )
            return

        invoice_id, amount, product_type = payment
        invoice_data = crypto_pay.check_invoice(invoice_id)

        if invoice_data and invoice_data.get("status") == "paid":
            with sqlite3.connect(DATABASE_NAME) as conn:
                cursor = conn.cursor()
                completed_date = datetime.now().isoformat()
                cursor.execute(
                    "UPDATE payments SET status = 'completed', completed_date = ? "
                    "WHERE invoice_id = ?",
                    (completed_date, invoice_id),
                )

                # Выдаём товар в зависимости от типа
                if product_type == "10 попыток":
                    cursor.execute(
                        "UPDATE users SET daily_limit = daily_limit + 10 "
                        "WHERE user_id = ?",
                        (user_id,),
                    )
                    success_message = (
                        "✅ Оплата подтверждена! Ваш лимит увеличен на 10 попыток!\n\n"
                        "Спасибо за покупку! 🎉"
                    )
                elif product_type == "Вся база дедиков":
                    cursor.execute(
                        "SELECT dedic_text FROM dedics WHERE is_used = FALSE"
                    )
                    all_dedics = cursor.fetchall()

                    if all_dedics:
                        # Формируем файл со всеми оставшимися дедиками
                        filename = f"dedics_{user_id}.txt"
                        with open(filename, "w", encoding="utf-8") as f:
                            for dedic in all_dedics:
                                f.write(dedic[0] + "\n")

                        await context.bot.send_document(
                            chat_id=user_id,
                            document=open(filename, "rb"),
                            caption=(
                                "✅ Оплата подтверждена! Вот все дедики из базы!\n\n"
                                "Спасибо за покупку! 🎉"
                            ),
                        )

                        os.remove(filename)
                        cursor.execute("UPDATE dedics SET is_used = TRUE")
                        success_message = "Все дедики отправлены в файле выше! 📦"
                    else:
                        success_message = (
                            "❌ К сожалению, в базе больше нет дедиков. "
                            "Средства будут возвращены."
                        )
                else:
                    # Донат / пожертвование
                    success_message = (
                        "✅ Спасибо за ваше пожертвование! "
                        "Вы поддерживаете развитие бота! 💖"
                    )

                conn.commit()

            await update.message.reply_text(
                success_message, reply_markup=get_main_keyboard()
            )
        else:
            await update.message.reply_text(
                "❌ Оплата не найдена или ещё не подтверждена. Попробуйте позже.",
                reply_markup=get_payment_check_keyboard(),
            )
    except Exception as e:
        logger.error("Ошибка при проверке платежа: %s", e)
        await update.message.reply_text(
            "❌ Произошла ошибка при проверке платежа. Попробуйте позже."
        )


async def check_subscription(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Проверяет подписку пользователя на новостной канал и начисляет бонус."""
    try:
        user_id = update.effective_user.id

        try:
            member = await context.bot.get_chat_member(CHANNEL_ID, user_id)
            is_subscribed = member.status in ["member", "administrator", "creator"]
        except TelegramError:
            is_subscribed = False

        if not is_subscribed:
            await update.message.reply_text(
                f"❌ Вы не подписаны на наш канал {NEWS_CHANNEL}!\n\n"
                f"Подпишитесь и попробуйте снова, чтобы получить бонус +2 дедика! 🎁",
                reply_markup=get_info_keyboard(),
            )
            return

        with sqlite3.connect(DATABASE_NAME) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT subscribed_bonus FROM users WHERE user_id = ?", (user_id,)
            )
            result = cursor.fetchone()

            if result and result[0]:
                await update.message.reply_text(
                    "✅ Вы уже получали бонус за подписку на канал!",
                    reply_markup=get_main_keyboard(),
                )
                return

            cursor.execute(
                "UPDATE users SET daily_limit = daily_limit + 2, "
                "subscribed_bonus = 1 WHERE user_id = ?",
                (user_id,),
            )
            conn.commit()

        await update.message.reply_text(
            "🎉 Спасибо за подписку! Ваш лимит увеличен на +2 дедика! 🎁",
            reply_markup=get_main_keyboard(),
        )
    except Exception as e:
        logger.error("Ошибка при проверке подписки: %s", e)
        await update.message.reply_text(
            "❌ Произошла ошибка при проверке подписки. Попробуйте позже."
        )


async def check_broadcasts(context: ContextTypes.DEFAULT_TYPE):
    """Фоновая задача: берёт одну pending-рассылку и отправляет всем активным юзерам."""
    try:
        with sqlite3.connect(DATABASE_NAME) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, message_text, photo_path, created_by "
                "FROM broadcasts WHERE status = 'pending' LIMIT 1"
            )
            broadcast = cursor.fetchone()

            if not broadcast:
                return

            broadcast_id, message_text, photo_path, created_by = broadcast

            # Помечаем рассылку как «в процессе», чтобы не взять её повторно
            cursor.execute(
                "UPDATE broadcasts SET status = 'processing' WHERE id = ?",
                (broadcast_id,),
            )
            conn.commit()

            cursor.execute("SELECT user_id FROM users WHERE is_active = 1")
            users = cursor.fetchall()

            success = 0
            failed = 0

            for user in users:
                try:
                    if photo_path and os.path.exists(photo_path):
                        with open(photo_path, "rb") as photo:
                            await context.bot.send_photo(
                                chat_id=user[0], photo=photo, caption=message_text
                            )
                    else:
                        await context.bot.send_message(
                            chat_id=user[0], text=message_text
                        )
                    success += 1
                except Exception as e:
                    failed += 1
                    logger.error(
                        "Не удалось отправить рассылку пользователю %s: %s",
                        user[0],
                        e,
                    )
                    # Пользователь заблокировал бота — помечаем неактивным
                    cursor.execute(
                        "UPDATE users SET is_active = 0 WHERE user_id = ?",
                        (user[0],),
                    )

            # Чистим временный файл изображения
            if photo_path and os.path.exists(photo_path):
                try:
                    os.remove(photo_path)
                except Exception as e:
                    logger.error("Не удалось удалить файл %s: %s", photo_path, e)

            completed_date = datetime.now().isoformat()
            cursor.execute(
                "UPDATE broadcasts SET status = 'completed', completed_date = ? "
                "WHERE id = ?",
                (completed_date, broadcast_id),
            )
            conn.commit()

            # Отправляем отчёт автору рассылки
            try:
                await context.bot.send_message(
                    chat_id=created_by,
                    text=(
                        f"✅ Рассылка #{broadcast_id} завершена:\n\n"
                        f"• ✅ Успешно: {success}\n"
                        f"• ❌ Не удалось: {failed}"
                    ),
                )
            except Exception:
                logger.error("Не удалось отправить отчёт админу %s", created_by)

    except Exception as e:
        logger.error("Ошибка при обработке рассылок: %s", e)


async def handle_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Роутер текстовых кнопок главного меню и подменю."""
    try:
        text = update.message.text

        # Главное меню
        if text == "🎁 Получить дедик":
            await claim_dedic(update, context)
        elif text == "📊 Моя статистика":
            await stats(update, context)
        elif text == "📜 Правила":
            await rules(update, context)
        elif text == "ℹ️ Доп информация":
            await info(update, context)
        elif text == "👥 Пригласить друзей":
            await invite_friends(update, context)
        elif text == "🛒 Покупка":
            await purchase(update, context)

        # Раздел «Покупка»
        elif text == "💰 Пожертвовать":
            await show_donation_options(update, context)
        elif text == "🔑 Купить попытки":
            await create_payment(update, context, 3.0, "10 попыток")
        elif text == "📦 Купить всю базу":
            await create_payment(update, context, 150.0, "Вся база дедиков")
        elif text == "🖥 Купить сервер":
            await buy_server(update, context)

        # Кнопки донатов
        elif text == "💎 1 USD":
            await create_payment(update, context, 1.0, "Пожертвование 1 USD")
        elif text == "💎 3 USD":
            await create_payment(update, context, 3.0, "Пожертвование 3 USD")
        elif text == "💎 5 USD":
            await create_payment(update, context, 5.0, "Пожертвование 5 USD")
        elif text == "💎 10 USD":
            await create_payment(update, context, 10.0, "Пожертвование 10 USD")

        # Проверки и навигация
        elif text == "✅ Проверить оплату":
            await check_payment(update, context)
        elif text == "✅ Проверить подписку":
            await check_subscription(update, context)
        elif text == "🔙 На главную":
            await update.message.reply_text(
                "Главное меню:", reply_markup=get_main_keyboard()
            )
        elif text == "🔙 Назад к покупкам":
            await purchase(update, context)
        elif text == "📢 Перейти в канал":
            await update.message.reply_text(
                f"👉 Наш новостной канал: {NEWS_CHANNEL}\n\n"
                f"Подписывайтесь, чтобы быть в курсе всех обновлений! 📢"
            )
    except Exception as e:
        logger.error("Ошибка обработки кнопки: %s", e)
        await update.message.reply_text(
            "❌ Произошла ошибка при обработке запроса. Попробуйте позже."
        )


async def error_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Глобальный обработчик необработанных исключений Telegram-бота."""
    logger.error("Ошибка при обработке обновления %s: %s", update, context.error)
    try:
        await update.message.reply_text(
            "❌ Произошла непредвиденная ошибка. Попробуйте позже."
        )
    except Exception:
        pass


# ==============================================================================
# 7. ТОЧКА ВХОДА
# ==============================================================================

def main():
    """Инициализирует БД, регистрирует обработчики и запускает long polling."""
    try:
        # 1. База данных и загрузка дедиков
        init_db()
        total, available = load_dedics_from_file(DEDICS_FILE)

        # 2. Создание приложения Telegram
        application = Application.builder().token(TOKEN).build()
        application.add_error_handler(error_handler)

        # 3. Планировщик рассылок (каждые 60 сек, первый запуск через 10 сек)
        job_queue: JobQueue = application.job_queue
        job_queue.run_repeating(check_broadcasts, interval=60, first=10)

        # 4. Обработчики команд и кнопок
        application.add_handler(CommandHandler("start", start))
        application.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, handle_buttons)
        )

        # 5. Запуск
        logger.info(
            "Бот запущен! Загружено %s дедиков, доступно: %s", total, available
        )
        print("Бот запущен! Нажмите Ctrl+C для остановки.")
        application.run_polling()
    except Exception as e:
        logger.error("Критическая ошибка при запуске бота: %s", e)
        print(f"Ошибка запуска бота: {e}")
        print("Проверьте .env (BOT_TOKEN) и наличие файла dedics.txt")


if __name__ == "__main__":
    main()