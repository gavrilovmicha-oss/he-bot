import os
import threading
import asyncio
import re
import logging
import html
import json
import base64
import urllib.request
import urllib.error
import urllib.parse
import time
import hashlib
import hmac
from datetime import datetime, timedelta, timezone, date
from html.parser import HTMLParser
from flask import Flask, request, jsonify
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.types import Message, InputMediaPhoto, InputMediaDocument, BotCommand, BufferedInputFile, ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
from aiogram.enums import ParseMode
from aiogram import types

logging.basicConfig(level=logging.INFO)

# --- Flask-заглушка и самопинг для Render ---
app = Flask(__name__)
# Принимаем уже сжатую в Mini App фотографию до 10 МБ плюс multipart-заголовки.
# Исходный файл до 20 МБ сжимается в браузере до отправки на сервер.
app.config["MAX_CONTENT_LENGTH"] = 11 * 1024 * 1024

@app.errorhandler(413)
def request_too_large(_error):
    return jsonify({"ok": False, "error": "Не удалось принять файл: после сжатия фотография должна быть меньше 10 МБ."}), 413

@app.route('/')
def home():
    return "Bot is alive!"
    
@app.after_request
def add_cors_headers(response):
    origin = request.headers.get("Origin")

    if origin == "https://gavrilovmicha-oss.github.io":
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Headers"] = (
            "Content-Type, X-Telegram-Init-Data"
        )
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Vary"] = "Origin"

    return response


def run_flask():
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)

threading.Thread(target=run_flask, daemon=True).start()

RENDER_URL = "https://he-bot.onrender.com"

def self_ping():
    """Периодически проверяет доступность Flask-сервера."""
    while True:
        time.sleep(600)
        try:
            req = urllib.request.Request(RENDER_URL, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req) as response:
                logging.info("Self-ping status: OK")
        except Exception as e:
            logging.warning(f"Self-ping error: {e}")

threading.Thread(target=self_ping, daemon=True).start()

# Глобальная переменная для безопасной связи Flask с главным циклом бота
main_loop = None

# --- Получение списка заданий для Mini App (только администратор) ---
@app.route('/api/tasks', methods=['GET', 'OPTIONS'])
def api_get_tasks():
    if request.method == 'OPTIONS':
        return jsonify({'status': 'ok'})

    user_id = validate_telegram_init_data(
        request.headers.get("X-Telegram-Init-Data", "")
    )
    if user_id is None:
        return jsonify({"ok": False, "error": "Доступ запрещён. Откройте приложение через Telegram."}), 403

    try:
        result = []
        for task in tasks_db:
            deadline_dt = task.get("deadline_dt")
            if isinstance(deadline_dt, datetime):
                deadline_iso = deadline_dt.date().isoformat()
            elif isinstance(deadline_dt, str):
                try:
                    deadline_iso = datetime.fromisoformat(deadline_dt).date().isoformat()
                except ValueError:
                    deadline_iso = ""
            else:
                deadline_iso = ""

            result.append({
                "sent_msg_id": task.get("sent_msg_id"),
                "subject": task.get("subject", ""),
                "task": task.get("task", ""),
                "deadline_str": task.get("deadline_str", ""),
                "deadline": deadline_iso,
                "difficulty": task.get("difficulty", "Среднее")
            })

        result.sort(key=lambda item: item.get("deadline") or "9999-12-31")
        return jsonify({"ok": True, "tasks": result})
    except Exception:
        logging.exception("Ошибка получения списка заданий для Mini App")
        return jsonify({"ok": False, "error": "Не удалось загрузить список заданий."}), 500


# --- Эндпоинт для приема и редактирования данных из Mini App с поддержкой CORS ---
@app.route('/api/add_task', methods=['POST', 'OPTIONS'])
def api_add_task():
    if request.method == 'OPTIONS':
        return jsonify({'status': 'ok'})

    try:
        # Поддерживаем и старый JSON, и новый multipart/form-data с фотографией.
        if request.is_json:
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return jsonify({"ok": False, "error": "Ожидался JSON-объект"}), 400
            photo = None
            init_data = request.headers.get("X-Telegram-Init-Data") or data.get("initData")
        else:
            data = request.form
            photo = request.files.get("photo")
            init_data = request.headers.get("X-Telegram-Init-Data")

        user_id = validate_telegram_init_data(init_data)
        if user_id is None:
            return jsonify({
                "ok": False,
                "error": "Доступ запрещён. Авторизация не пройдена. Откройте форму через Telegram."
            }), 403

        subject_raw = data.get("subject", "")
        task_raw = data.get("text", "")
        date_raw = data.get("date", "")
        difficulty = data.get("difficulty", "Среднее")
        edit_sent_msg_id = data.get("sent_msg_id")

        if not all(isinstance(value, str) for value in (subject_raw, task_raw, date_raw, difficulty)):
            return jsonify({"ok": False, "error": "Некорректный формат полей"}), 400

        subject = subject_raw.strip()
        task_text = task_raw.strip()
        date_str = date_raw.strip()
        difficulty = difficulty.strip()

        if not subject or not task_text or not date_str:
            return jsonify({"ok": False, "error": "Не все поля заполнены"}), 400
        if len(subject) > 100 or len(task_text) > 3500 or len(date_str) > 50:
            return jsonify({"ok": False, "error": "Слишком длинное значение поля"}), 400
        if difficulty not in ("Лёгкое", "Легкое", "Среднее", "Сложное", "лёгкое", "легкое", "среднее", "сложное"):
            return jsonify({"ok": False, "error": "Неизвестный уровень сложности"}), 400
        if parse_deadline_date(date_str) is None:
            return jsonify({"ok": False, "error": "Дата должна быть в формате ДД.ММ или ДД.ММ.ГГГГ"}), 400

        photo_bytes = None
        photo_filename = None
        if photo and photo.filename:
            allowed_mimes = {
                "image/jpeg": ("jpg", lambda b: b.startswith(b"\xff\xd8\xff")),
                "image/png": ("png", lambda b: b.startswith(b"\x89PNG\r\n\x1a\n")),
                "image/webp": ("webp", lambda b: len(b) >= 12 and b[:4] == b"RIFF" and b[8:12] == b"WEBP"),
            }
            mime_info = allowed_mimes.get(photo.mimetype)
            if mime_info is None:
                return jsonify({"ok": False, "error": "Поддерживаются только фотографии JPG, PNG и WebP."}), 400

            photo_bytes = photo.read(10 * 1024 * 1024 + 1)
            if not photo_bytes:
                return jsonify({"ok": False, "error": "Выбранный файл пустой."}), 400
            if len(photo_bytes) > 10 * 1024 * 1024:
                return jsonify({"ok": False, "error": "Размер фотографии не должен превышать 10 МБ."}), 400
            extension, signature_check = mime_info
            if not signature_check(photo_bytes):
                return jsonify({"ok": False, "error": "Содержимое файла не похоже на выбранный формат изображения."}), 400
            photo_filename = f"homework_photo.{extension}"

        if edit_sent_msg_id not in (None, "", 0, "0"):
            try:
                edit_sent_msg_id = int(edit_sent_msg_id)
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "Некорректный ID сообщения"}), 400
            if edit_sent_msg_id <= 0:
                return jsonify({"ok": False, "error": "Некорректный ID сообщения"}), 400
            if not any(t.get("sent_msg_id") == edit_sent_msg_id for t in tasks_db):
                return jsonify({"ok": False, "error": "Задание для редактирования не найдено"}), 404
        else:
            edit_sent_msg_id = None

        formatted_text = format_homework_text(subject, task_text, date_str)
        if photo_bytes and len(formatted_text) > 1024:
            return jsonify({"ok": False, "error": "Для задания с фотографией подпись Telegram должна быть не длиннее 1024 символов. Сократите описание."}), 400

        async def send_or_edit_and_save():
            is_edit = bool(edit_sent_msg_id)

            if is_edit:
                msg_id_int = int(edit_sent_msg_id)
                if photo_bytes:
                    media = InputMediaPhoto(
                        media=BufferedInputFile(photo_bytes, filename=photo_filename),
                        caption=formatted_text,
                        parse_mode=ParseMode.HTML
                    )
                    try:
                        await bot.edit_message_media(
                            chat_id=TARGET_CHAT_ID,
                            message_id=msg_id_int,
                            media=media
                        )
                        sent_msg_id = msg_id_int
                    except Exception:
                        # Если исходное сообщение было текстовым, Telegram не может
                        # превратить его в фото. Публикуем фото, затем удаляем старое.
                        sent = await bot.send_photo(
                            chat_id=TARGET_CHAT_ID,
                            message_thread_id=TARGET_THREAD_ID,
                            photo=BufferedInputFile(photo_bytes, filename=photo_filename),
                            caption=formatted_text,
                            parse_mode=ParseMode.HTML
                        )
                        try:
                            await bot.delete_message(
                                chat_id=TARGET_CHAT_ID,
                                message_id=msg_id_int
                            )
                        except Exception:
                            logging.warning("Новое фото опубликовано, но старое сообщение удалить не удалось.")
                        sent_msg_id = sent.message_id
                else:
                    try:
                        await bot.edit_message_text(
                            chat_id=TARGET_CHAT_ID,
                            message_id=msg_id_int,
                            text=formatted_text,
                            parse_mode=ParseMode.HTML
                        )
                    except Exception:
                        # Если это фото, меняем только подпись; фото сохраняется.
                        await bot.edit_message_caption(
                            chat_id=TARGET_CHAT_ID,
                            message_id=msg_id_int,
                            caption=formatted_text,
                            parse_mode=ParseMode.HTML
                        )
                    sent_msg_id = msg_id_int

                user_msg_id = sent_msg_id
            else:
                if photo_bytes:
                    sent = await bot.send_photo(
                        chat_id=TARGET_CHAT_ID,
                        message_thread_id=TARGET_THREAD_ID,
                        photo=BufferedInputFile(photo_bytes, filename=photo_filename),
                        caption=formatted_text,
                        parse_mode=ParseMode.HTML
                    )
                else:
                    sent = await bot.send_message(
                        chat_id=TARGET_CHAT_ID,
                        message_thread_id=TARGET_THREAD_ID,
                        text=formatted_text,
                        parse_mode=ParseMode.HTML
                    )

                sent_msg_id = sent.message_id
                user_msg_id = int(time.time() * 1000000)

            if is_edit and sent_msg_id != edit_sent_msg_id:
                # При замене текстового сообщения фотографией Telegram выдаёт новый ID.
                # Обновляем ID существующей записи, чтобы не создавать дубликат.
                for stored_task in tasks_db:
                    if stored_task.get("sent_msg_id") == edit_sent_msg_id:
                        stored_task["sent_msg_id"] = sent_msg_id
                        break

            await register_or_update_task(
                subject=subject,
                task=task_text,
                deadline_str=date_str,
                difficulty=difficulty,
                user_msg_id=user_msg_id,
                sent_msg_id=sent_msg_id,
                force_new=not is_edit
            )

        if main_loop is None or not main_loop.is_running():
            return jsonify({"ok": False, "error": "Бот временно недоступен"}), 503

        future = asyncio.run_coroutine_threadsafe(send_or_edit_and_save(), main_loop)
        future.result(timeout=30)
        return jsonify({"ok": True})

    except Exception as e:
        logging.exception("Ошибка в API /api/add_task")
        return jsonify({"ok": False, "error": "Не удалось добавить задание. Проверьте файл и попробуйте ещё раз."}), 500


# --- Настройки бота ---
BOT_TOKEN = os.environ.get("BOT_TOKEN")
TARGET_CHAT_ID = -1002211821382  # ID группы
TARGET_THREAD_ID = 6488          # ID темы (topic)
ADMIN_ID = 1796699299            # ID администратора

MSK_TZ = timezone(timedelta(hours=3))
ALLOWED_USERS = [1796699299]
TASKS_FILE = "tasks.json"

# Постоянное хранилище предметов в GitHub. Токен задаётся только в Render Environment.
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GITHUB_REPO_OWNER = os.environ.get("GITHUB_REPO_OWNER", "gavrilovmicha-oss").strip()
GITHUB_REPO_NAME = os.environ.get("GITHUB_REPO_NAME", "he-bot").strip()
GITHUB_BRANCH = os.environ.get("GITHUB_BRANCH", "main").strip()
GITHUB_SUBJECTS_PATH = os.environ.get("GITHUB_SUBJECTS_PATH", "subjects.json").strip()
_subjects_lock = threading.RLock()
_subjects_sha = None

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

tasks_db = []

# Список предметов Mini App загружается с опубликованной страницы GitHub Pages.
# Это позволяет менять предметы в HTML при смене семестра без правки Python-кода.
MINI_APP_URL = "https://gavrilovmicha-oss.github.io/he-bot/"
_subjects_cache = []
_subjects_cache_at = 0
_subject_callback_map = {}  # ключ: (telegram_user_id, индекс предмета)

MENU_WEEK = "📅 Что задано на этой неделе?"
MENU_SUBJECT = "📚 Задания по предмету"
MENU_PRIORITY = "⏰ Что нужно сдать в первую очередь?"


def main_menu_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=MENU_WEEK)],
            [KeyboardButton(text=MENU_SUBJECT)],
            [KeyboardButton(text=MENU_PRIORITY)],
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Выберите, что вас интересует"
    )


class SubjectOptionsParser(HTMLParser):
    """Извлекает option из select#subject на странице Mini App."""
    def __init__(self):
        super().__init__()
        self.in_subject_select = False
        self.in_option = False
        self.option_disabled = False
        self.current_text = []
        self.subjects = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag.lower() == "select" and attrs.get("id") == "subject":
            self.in_subject_select = True
        elif self.in_subject_select and tag.lower() == "option":
            self.in_option = True
            self.option_disabled = "disabled" in attrs
            self.current_text = []

    def handle_data(self, data):
        if self.in_subject_select and self.in_option:
            self.current_text.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "option" and self.in_option:
            value = " ".join("".join(self.current_text).split()).strip()
            if value and not self.option_disabled:
                self.subjects.append(value)
            self.in_option = False
        elif tag.lower() == "select" and self.in_subject_select:
            self.in_subject_select = False


def github_api_request(method, path, payload=None):
    """Выполняет запрос к GitHub Contents API. Токен не передаётся клиенту."""
    if not GITHUB_TOKEN:
        raise RuntimeError("На Render не задана переменная GITHUB_TOKEN")
    url = f"https://api.github.com/repos/{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}/contents/{urllib.parse.quote(path, safe='/')}"
    if "?" not in url:
        url += "?ref=" + urllib.parse.quote(GITHUB_BRANCH, safe="")
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "HomeworkBot"
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            raw = response.read()
            return json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        if exc.code == 404:
            raise RuntimeError(f"Файл {GITHUB_SUBJECTS_PATH} не найден в ветке {GITHUB_BRANCH} репозитория {GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}") from exc
        raise RuntimeError(f"GitHub API вернул HTTP {exc.code}: {detail[:300]}") from exc


def normalize_subjects(items):
    result = []
    seen_ids = set()
    seen_names = set()
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        subject_id = str(item.get("id", "")).strip()
        name = " ".join(str(item.get("name", "")).split()).strip()
        if not subject_id or not name or subject_id in seen_ids or name.casefold() in seen_names:
            continue
        result.append({"id": subject_id, "name": name})
        seen_ids.add(subject_id)
        seen_names.add(name.casefold())
    return result


def load_subjects_from_github():
    global _subjects_sha
    logging.info(
        "GitHub: запрашиваем %s из %s/%s (ветка %s)",
        GITHUB_SUBJECTS_PATH, GITHUB_REPO_OWNER, GITHUB_REPO_NAME, GITHUB_BRANCH
    )
    if not GITHUB_TOKEN:
        raise RuntimeError("Переменная GITHUB_TOKEN не задана в окружении Render")
    data = github_api_request("GET", GITHUB_SUBJECTS_PATH)
    try:
        decoded = base64.b64decode(data.get("content", "")).decode("utf-8-sig")
        document = json.loads(decoded)
    except Exception as exc:
        raise RuntimeError("Не удалось прочитать содержимое subjects.json") from exc
    subjects = normalize_subjects(document.get("subjects", []))
    if not subjects:
        raise RuntimeError("В subjects.json нет ни одного корректного предмета")
    _subjects_sha = data.get("sha")
    logging.info("GitHub: subjects.json успешно прочитан; загружено предметов: %d", len(subjects))
    return subjects


def save_subjects_to_github(subjects):
    global _subjects_sha
    # Всегда перечитываем SHA непосредственно перед записью, чтобы не затереть внешние изменения.
    current = github_api_request("GET", GITHUB_SUBJECTS_PATH)
    document = {"version": 1, "subjects": normalize_subjects(subjects)}
    encoded = base64.b64encode((json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")).decode("ascii")
    payload = {
        "message": "Update subjects list via HomeworkBot",
        "content": encoded,
        "sha": current.get("sha"),
        "branch": GITHUB_BRANCH
    }
    result = github_api_request("PUT", GITHUB_SUBJECTS_PATH, payload)
    _subjects_sha = result.get("content", {}).get("sha")
    logging.info("GitHub: subjects.json успешно сохранён; предметов: %d", len(document["subjects"]))


def fetch_subjects_from_mini_app():
    """Сначала загружает постоянный список из GitHub; HTML и база — резервные варианты."""
    global _subjects_cache, _subjects_cache_at
    now = time.time()
    if _subjects_cache and now - _subjects_cache_at < 60:
        return [item["name"] if isinstance(item, dict) else str(item) for item in _subjects_cache]

    try:
        with _subjects_lock:
            subjects = load_subjects_from_github()
        _subjects_cache = subjects
        _subjects_cache_at = now
        return [item["name"] for item in subjects]
    except Exception:
        logging.exception("Не удалось получить предметы из GitHub; пробуем резервные источники")

    try:
        req = urllib.request.Request(MINI_APP_URL, headers={"User-Agent": "Mozilla/5.0 (compatible; HomeworkBot/1.0)"})
        with urllib.request.urlopen(req, timeout=8) as response:
            page = response.read().decode("utf-8", errors="replace")
        parser = SubjectOptionsParser()
        parser.feed(page)
        subjects = list(dict.fromkeys(parser.subjects))
        if subjects:
            return subjects
    except Exception:
        logging.exception("Не удалось получить список предметов из Mini App")
    return sorted({str(t.get("subject", "")).strip() for t in tasks_db if t.get("subject")})


@app.route('/api/subjects', methods=['GET', 'POST', 'OPTIONS'])
def api_subjects():
    """Защищённое API списка предметов: просмотр, добавление, переименование, удаление."""
    global _subjects_cache, _subjects_cache_at
    if request.method == 'OPTIONS':
        return jsonify({"ok": True})
    user_id = validate_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if user_id is None or user_id != ADMIN_ID:
        return jsonify({"ok": False, "error": "Доступ запрещён. Откройте приложение через Telegram."}), 403

    try:
        with _subjects_lock:
            subjects = load_subjects_from_github()
            if request.method == 'GET':
                return jsonify({"ok": True, "subjects": subjects})

            data = request.get_json(silent=True) or {}
            action = str(data.get("action", "")).strip().lower()
            if action == "add":
                name = " ".join(str(data.get("name", "")).split()).strip()
                if not name or len(name) > 100:
                    return jsonify({"ok": False, "error": "Название должно содержать от 1 до 100 символов."}), 400
                if any(x["name"].casefold() == name.casefold() for x in subjects):
                    return jsonify({"ok": False, "error": "Такой предмет уже существует."}), 409
                used = {x["id"] for x in subjects}
                index = 1
                while f"subject_{index:03d}" in used:
                    index += 1
                subjects.append({"id": f"subject_{index:03d}", "name": name})

            elif action == "rename":
                subject_id = str(data.get("id", "")).strip()
                name = " ".join(str(data.get("name", "")).split()).strip()
                if not name or len(name) > 100:
                    return jsonify({"ok": False, "error": "Название должно содержать от 1 до 100 символов."}), 400
                target = next((x for x in subjects if x["id"] == subject_id), None)
                if target is None:
                    return jsonify({"ok": False, "error": "Предмет не найден."}), 404
                if any(x["id"] != subject_id and x["name"].casefold() == name.casefold() for x in subjects):
                    return jsonify({"ok": False, "error": "Такой предмет уже существует."}), 409
                old_name = target["name"]
                target["name"] = name
                changed = False
                for task in tasks_db:
                    if str(task.get("subject", "")).strip() == old_name:
                        task["subject"] = name
                        changed = True
                if changed and main_loop is not None and main_loop.is_running():
                    async def update_published_messages():
                        for task in tasks_db:
                            if task.get("subject") != name:
                                continue
                            message_id = task.get("sent_msg_id")
                            if not message_id:
                                continue
                            formatted = format_homework_text(name, task.get("task", ""), task.get("deadline_str", ""))
                            try:
                                await bot.edit_message_text(chat_id=TARGET_CHAT_ID, message_id=message_id, text=formatted, parse_mode=ParseMode.HTML)
                            except Exception:
                                try:
                                    await bot.edit_message_caption(chat_id=TARGET_CHAT_ID, message_id=message_id, caption=formatted, parse_mode=ParseMode.HTML)
                                except Exception:
                                    logging.warning("Не удалось обновить опубликованное сообщение %s после переименования предмета", message_id)
                        await save_tasks()
                    asyncio.run_coroutine_threadsafe(update_published_messages(), main_loop).result(timeout=45)

            elif action == "delete":
                subject_id = str(data.get("id", "")).strip()
                before = len(subjects)
                subjects = [x for x in subjects if x["id"] != subject_id]
                if len(subjects) == before:
                    return jsonify({"ok": False, "error": "Предмет не найден."}), 404
            else:
                return jsonify({"ok": False, "error": "Неизвестное действие."}), 400

            save_subjects_to_github(subjects)
            _subjects_cache = subjects
            _subjects_cache_at = time.time()
            return jsonify({"ok": True, "subjects": subjects})
    except Exception as exc:
        logging.exception("Ошибка API /api/subjects")
        return jsonify({"ok": False, "error": str(exc)}), 503



def get_task_deadline(task):
    """Нормализует сохранённый дедлайн к aware datetime."""
    value = task.get("deadline_dt")
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=MSK_TZ)
    return value.astimezone(MSK_TZ)


def task_is_not_past(task, today=None):
    deadline = get_task_deadline(task)
    return bool(deadline and deadline.date() >= (today or datetime.now(MSK_TZ).date()))


def format_task_line(task):
    subject = html.escape(str(task.get("subject", "Без предмета")))
    description = html.escape(str(task.get("task", "")))
    return f"• <b>{subject}</b> — {description}"


def validate_telegram_init_data(init_data: str):
    """Проверяет подлинность Telegram Mini App и ID пользователя."""

    if not init_data or not BOT_TOKEN:
        return None

    try:
        data = dict(urllib.parse.parse_qsl(
            init_data,
            keep_blank_values=True
        ))

        received_hash = data.pop("hash", None)

        if not received_hash:
            return None

        data_check_string = "\n".join(
            f"{key}={value}"
            for key, value in sorted(data.items())
        )

        secret_key = hmac.new(
            b"WebAppData",
            BOT_TOKEN.encode(),
            hashlib.sha256
        ).digest()

        calculated_hash = hmac.new(
            secret_key,
            data_check_string.encode(),
            hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(
            calculated_hash,
            received_hash
        ):
            return None

        auth_date = int(data.get("auth_date", 0))
        now = time.time()

        # Не принимаем пустую, слишком старую или будущую дату авторизации.
        if auth_date <= 0 or now - auth_date > 3600 or auth_date > now + 60:
            return None

        user = json.loads(data.get("user", "{}"))
        user_id = user.get("id")

        if user_id not in ALLOWED_USERS:
            return None

        return user_id

    except Exception as e:
        logging.warning(f"Ошибка проверки Mini App: {e}")
        return None

# --- Синхронизация и восстановление через Telegram ---

def parse_tasks_json(data):
    """Преобразует строковые ISO-даты из JSON обратно в объекты datetime"""
    loaded = []
    for item in data:
        task = item.copy()
        if isinstance(task.get("deadline_dt"), str):
            task["deadline_dt"] = datetime.fromisoformat(task["deadline_dt"])
        if isinstance(task.get("reminder_dt"), str):
            task["reminder_dt"] = datetime.fromisoformat(task["reminder_dt"])
        loaded.append(task)
    return loaded

async def save_tasks():
    """Сохраняет задачи локально и отправляет бэкап в Telegram админу"""
    try:
        serializable_data = []
        for task in tasks_db:
            item = task.copy()
            if isinstance(item["deadline_dt"], datetime):
                item["deadline_dt"] = item["deadline_dt"].isoformat()
            if isinstance(item["reminder_dt"], datetime):
                item["reminder_dt"] = item["reminder_dt"].isoformat()
            serializable_data.append(item)
        
        json_bytes = json.dumps(serializable_data, ensure_ascii=False, indent=2).encode('utf-8')
        
        with open(TASKS_FILE, "wb") as f:
            f.write(json_bytes)
            
        input_file = BufferedInputFile(json_bytes, filename="tasks.json")
        await bot.send_document(
            chat_id=ADMIN_ID,
            document=input_file,
            caption="#BACKUP_TASKS_DATA"
        )
    except Exception as e:
        logging.error(f"Ошибка при сохранении задач: {e}")

async def restore_tasks_from_telegram():
    """Читает локальный бэкап при старте сервера"""
    global tasks_db
    try:
        if os.path.exists(TASKS_FILE):
            with open(TASKS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                tasks_db = parse_tasks_json(data)
                logging.info(f"База загружена из локального файла. Задач: {len(tasks_db)}")
                return
    except Exception as e:
        logging.warning(f"Ошибка чтения локального файла: {e}")

    logging.info("Локальный файл не найден. Ожидание первого сохранения/бэкапа...")
    tasks_db = []

# --- Парсинг и форматирование ---

def parse_deadline_date(deadline_str: str):
    match = re.search(r'(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?', deadline_str)
    if not match:
        return None

    p1, p2 = int(match.group(1)), int(match.group(2))
    year = int(match.group(3)) if match.group(3) else datetime.now(MSK_TZ).year
    if year < 100:
        year += 2000

    day, month = p1, p2
    if month > 12 and p1 <= 12:
        day, month = p2, p1

    try:
        return datetime(year, month, day, 0, 0, 0, tzinfo=MSK_TZ)
    except ValueError:
        return None

def format_homework_text(subject: str, task: str, deadline: str) -> str:
    return (
        f"<b>Предмет:</b> {html.escape(subject)}\n\n"
        f"{html.escape(task)}\n\n"
        f"<b>Срок сдачи:</b> <u>{html.escape(deadline)}</u>"
    )

async def register_or_update_task(
    subject: str,
    task: str,
    deadline_str: str,
    difficulty: str,
    user_msg_id: int,
    sent_msg_id: int,
    force_new: bool = False
):
    deadline_dt = parse_deadline_date(deadline_str)
    if deadline_dt:
        diff_lower = difficulty.lower()
        if "легк" in diff_lower or "лёгк" in diff_lower:
            offset_hours = 7
        elif "средн" in diff_lower:
            offset_hours = 12
        else:
            offset_hours = 31

        reminder_dt = deadline_dt - timedelta(hours=offset_hours)

        existing = None
        if not force_new:
            existing = next(
                (t for t in tasks_db if (sent_msg_id and t.get("sent_msg_id") == sent_msg_id) or (user_msg_id and t.get("user_msg_id") == user_msg_id)),
                None
            )

        if existing:
            existing["subject"] = subject
            existing["task"] = task
            existing["deadline_str"] = deadline_str
            existing["deadline_dt"] = deadline_dt
            existing["reminder_dt"] = reminder_dt
            existing["difficulty"] = difficulty
            existing["reminded"] = False
            if sent_msg_id:
                existing["sent_msg_id"] = sent_msg_id
        else:
            tasks_db.append({
                "user_msg_id": user_msg_id,
                "sent_msg_id": sent_msg_id,
                "subject": subject,
                "task": task,
                "deadline_str": deadline_str,
                "deadline_dt": deadline_dt,
                "reminder_dt": reminder_dt,
                "difficulty": difficulty,
                "reminded": False
            })
        await save_tasks()

# --- КОМАНДЫ ---

@dp.message(Command("tasks", "hw"))
async def show_tasks_list(message: Message):
    try:
        now_msk = datetime.now(MSK_TZ)
        active_tasks = []
        for t in tasks_db:
            dt = t["deadline_dt"]
            if isinstance(dt, str):
                dt = datetime.fromisoformat(dt)
            if dt >= now_msk:
                active_tasks.append(t)

        if not active_tasks:
            await message.answer("Список задач пуст.", parse_mode=ParseMode.HTML)
            return

        active_tasks.sort(key=lambda x: x["deadline_dt"] if isinstance(x["deadline_dt"], datetime) else datetime.fromisoformat(x["deadline_dt"]))

        text_lines = ["<b>Список предстоящих дедлайнов:</b>\n"]
        for idx, t in enumerate(active_tasks, 1):
            subj = html.escape(t["subject"])
            tsk = html.escape(t["task"])
            dl = html.escape(t["deadline_str"])
            text_lines.append(f"{idx}. <b>{subj}</b> — {tsk}\n   Срок сдачи: <u>{dl}</u>\n")

        await message.answer("\n".join(text_lines), parse_mode=ParseMode.HTML)
    except Exception as e:
        logging.error(f"Ошибка в /tasks: {e}")
        await message.answer(f"Произошла ошибка при получении списка задач: {e}")

@dp.message(Command("subject", "predmet"))
async def show_subject_tasks(message: Message, command: CommandObject):
    try:
        now_msk = datetime.now(MSK_TZ)
        active_tasks = []
        for t in tasks_db:
            dt = t["deadline_dt"]
            if isinstance(dt, str):
                dt = datetime.fromisoformat(dt)
            if dt >= now_msk:
                active_tasks.append(t)

        if not active_tasks:
            await message.answer("Список задач пуст.", parse_mode=ParseMode.HTML)
            return

        if not command.args or not command.args.strip():
            subjects = sorted(list({t["subject"] for t in active_tasks}))
            subj_list = "\n".join([f"• {html.escape(s)}" for s in subjects])
            await message.answer(
                f"<b>Предметы с активными заданиями:</b>\n\n{subj_list}\n\n"
                f"<i>Для поиска введите: /subject [название предмета]</i>",
                parse_mode=ParseMode.HTML
            )
            return

        query = command.args.strip().lower()
        matched_tasks = [t for t in active_tasks if query in t["subject"].lower()]

        if not matched_tasks:
            await message.answer(f"Заданий по запросу «<b>{html.escape(command.args.strip())}</b>» не найдено.", parse_mode=ParseMode.HTML)
            return

        matched_tasks.sort(key=lambda x: x["deadline_dt"] if isinstance(x["deadline_dt"], datetime) else datetime.fromisoformat(x["deadline_dt"]))

        text_lines = [f"<b>Задания по предмету «{html.escape(matched_tasks[0]['subject'])}»:</b>\n"]
        for idx, t in enumerate(matched_tasks, 1):
            tsk = html.escape(t["task"])
            dl = html.escape(t["deadline_str"])
            text_lines.append(f"{idx}. {tsk}\n   Срок сдачи: <u>{dl}</u>\n")

        await message.answer("\n".join(text_lines), parse_mode=ParseMode.HTML)
    except Exception as e:
        await message.answer(f"Произошла ошибка: {e}")

@dp.message(lambda message: message.text == MENU_WEEK)
async def menu_week(message: Message):
    today = datetime.now(MSK_TZ).date()
    weekday = today.weekday()  # Пн=0 ... Вс=6

    # Пн–Чт: показываем со следующего дня до пятницы.
    # Пт–Вс: сразу показываем следующую учебную неделю Пн–Пт.
    if weekday <= 3:
        first_day = today + timedelta(days=1)
        last_day = today + timedelta(days=(4 - weekday))
        title = "Домашние задания на оставшуюся неделю"
    else:
        days_until_next_monday = 7 - weekday
        first_day = today + timedelta(days=days_until_next_monday)
        last_day = first_day + timedelta(days=4)
        title = "Домашние задания на следующую неделю"

    grouped = {}
    for task in tasks_db:
        deadline = get_task_deadline(task)
        if deadline and first_day <= deadline.date() <= last_day:
            grouped.setdefault(deadline.date(), []).append(task)

    lines = [f"<b>{title}</b>\n"]
    day_names = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница"]
    current = first_day
    while current <= last_day:
        lines.append(f"\n<b>{day_names[current.weekday()]}, {current.strftime('%d.%m')}</b>")
        day_tasks = grouped.get(current, [])
        if day_tasks:
            day_tasks.sort(key=lambda t: (str(t.get("subject", "")).casefold(), str(t.get("task", "")).casefold()))
            lines.extend(format_task_line(task) for task in day_tasks)
        else:
            lines.append("На этот день заданий для сдачи нет.")
        current += timedelta(days=1)

    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=main_menu_keyboard())


@dp.message(lambda message: message.text == MENU_SUBJECT)
async def menu_subject(message: Message):
    subjects = await asyncio.to_thread(fetch_subjects_from_mini_app)
    if not subjects:
        await message.answer("Список предметов пока не удалось загрузить. Попробуйте позже.", reply_markup=main_menu_keyboard())
        return

    global _subject_callback_map
    user_id = message.from_user.id if message.from_user else 0
    for i, subject in enumerate(subjects):
        _subject_callback_map[(user_id, str(i))] = subject
    rows = []
    for i, subject in enumerate(subjects):
        rows.append([InlineKeyboardButton(text=subject[:64], callback_data=f"subject:{i}")])
    keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
    await message.answer("<b>Выберите предмет:</b>", parse_mode=ParseMode.HTML, reply_markup=keyboard)


@dp.callback_query(lambda callback: bool(callback.data and callback.data.startswith("subject:")))
async def show_tasks_for_selected_subject(callback: CallbackQuery):
    index = callback.data.split(":", 1)[1]
    user_id = callback.from_user.id if callback.from_user else 0
    subject = _subject_callback_map.get((user_id, index))
    if not subject:
        await callback.answer("Список предметов устарел. Откройте его заново.", show_alert=True)
        return

    today = datetime.now(MSK_TZ).date()
    matched = [t for t in tasks_db if str(t.get("subject", "")).strip().casefold() == subject.casefold() and task_is_not_past(t, today)]
    matched.sort(key=lambda t: get_task_deadline(t) or datetime.max.replace(tzinfo=MSK_TZ))

    if not matched:
        text = f"По предмету <b>{html.escape(subject)}</b> сейчас нет актуальных заданий."
    else:
        lines = [f"<b>Задания по предмету «{html.escape(subject)}»</b>\n"]
        for task in matched:
            deadline = get_task_deadline(task)
            deadline_text = deadline.strftime("%d.%m.%Y") if deadline else "не указан"
            lines.append(
                f"<b>Срок сдачи:</b> {deadline_text}\n"
                f"<b>Задание:</b> {html.escape(str(task.get('task', '')))}\n"
            )
        text = "\n".join(lines)

    await callback.message.answer(text, parse_mode=ParseMode.HTML, reply_markup=main_menu_keyboard())
    await callback.answer()


@dp.message(lambda message: message.text == MENU_PRIORITY)
async def menu_priority(message: Message):
    today = datetime.now(MSK_TZ).date()
    grouped = {}
    for task in tasks_db:
        deadline = get_task_deadline(task)
        if deadline and deadline.date() >= today:
            grouped.setdefault(deadline.date(), []).append(task)

    nearest_dates = sorted(grouped)[:2]
    if not nearest_dates:
        await message.answer("Сейчас нет предстоящих заданий для сдачи.", reply_markup=main_menu_keyboard())
        return

    day_names = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
    lines = ["<b>Ближайшие домашние задания</b>\n"]
    for day in nearest_dates:
        lines.append(f"\n<b>{day_names[day.weekday()]}, {day.strftime('%d.%m')}</b>")
        grouped[day].sort(key=lambda t: str(t.get("subject", "")).casefold())
        lines.extend(format_task_line(task) for task in grouped[day])

    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=main_menu_keyboard())


@dp.message(Command("add"))
async def cmd_add(message: Message):
    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="📝 Открыть форму ДЗ", web_app=types.WebAppInfo(url="https://gavrilovmicha-oss.github.io/he-bot/?v=2"))]
    ])
    await message.answer("Нажми на кнопку ниже, чтобы открыть форму добавления задания:", reply_markup=kb)

@dp.message(Command("start"))
async def cmd_start(message: Message, command: CommandObject):
    if command.args and command.args.startswith("hw_"):
        if ALLOWED_USERS and message.from_user.id not in ALLOWED_USERS:
            await message.answer("Отказано в доступе.")
            return
        try:
            raw_data = urllib.parse.unquote(command.args[3:])
            parts = [p.strip() for p in raw_data.split('|')]
            
            if len(parts) >= 3:
                subject, task_text, date_str = parts[0], parts[1], parts[2]
                difficulty = parts[3] if len(parts) >= 4 else "Среднее"
                
                formatted_text = format_homework_text(subject, task_text, date_str)

                sent = await bot.send_message(
                    chat_id=TARGET_CHAT_ID,
                    message_thread_id=TARGET_THREAD_ID,
                    text=formatted_text,
                    parse_mode=ParseMode.HTML
                )
                
                await register_or_update_task(subject, task_text, date_str, difficulty, message.message_id, sent.message_id, force_new=True)

                await message.answer("✅ Задание успешно добавлено через Mini App и опубликовано в группу!")
            else:
                await message.answer("❌ Ошибка: поврежден формат данных задания.")
        except Exception as e:
            logging.error(f"Ошибка при обработке start-параметра: {e}")
            await message.answer(f"❌ Произошла ошибка: {e}")
        return

    await message.answer(
        "Здравствуйте! Что вас интересует?",
        reply_markup=main_menu_keyboard()
    )


# --- ОБРАБОТКА ДАННЫХ ИЗ MINI APP (Старый метод на всякий случай) ---

@dp.message(lambda message: message.web_app_data is not None)
async def handle_web_app_data(message: types.Message):
    try:
        if (
            not message.from_user
            or message.from_user.id not in ALLOWED_USERS
        ):
            await message.answer("⛔ Доступ запрещён.")
            return
        data = json.loads(message.web_app_data.data)
        subject = data.get("subject")
        task_text = data.get("text")
        date_str = data.get("date")
        difficulty = data.get("difficulty", "Среднее")
        
        if not subject or not task_text or not date_str:
            await message.answer("❌ Ошибка: заполнены не все поля.")
            return

        formatted_text = format_homework_text(subject, task_text, date_str)

        sent = await bot.send_message(
            chat_id=TARGET_CHAT_ID,
            message_thread_id=TARGET_THREAD_ID,
            text=formatted_text,
            parse_mode=ParseMode.HTML
        )
        
        await register_or_update_task(subject, task_text, date_str, difficulty, message.message_id, sent.message_id, force_new=True)
        await message.answer("✅ Успешно добавлено через Mini App!")
    except Exception as e:
        logging.error(f"КРИТИЧЕСКАЯ ОШИБКА WEB APP: {e}")
        await message.answer(f"❌ Ошибка в коде: {e}")

# --- ОБРАБОТКА СООБЩЕНИЙ В ЛС (СТАРЫЙ МЕТОД С ЧЕРТОЧКАМИ) ---

media_groups = {}

async def process_media_group(media_group_id: str):
    await asyncio.sleep(1.5)
    messages = media_groups.pop(media_group_id, [])
    if not messages:
        return

    # Сортируем сообщения внутри альбома по их id (Telegram гарантирует возрастание ID для альбомов)
    messages.sort(key=lambda m: m.message_id)

    first_msg_with_caption = next((m for m in messages if m.caption), messages[0])
    caption_raw = first_msg_with_caption.caption or ""
    
    parts = [p.strip() for p in caption_raw.split('|')]
    if len(parts) >= 3:
        formatted_text = format_homework_text(parts[0], parts[1], parts[2])
    else:
        formatted_text = html.escape(caption_raw)

    media = []
    for i, msg in enumerate(messages):
        cap = formatted_text if i == 0 else ""
        if msg.photo:
            media.append(InputMediaPhoto(media=msg.photo[-1].file_id, caption=cap, parse_mode=ParseMode.HTML))
        elif msg.document:
            media.append(InputMediaDocument(media=msg.document.file_id, caption=cap, parse_mode=ParseMode.HTML))

    try:
        sent_msg_id = None
        if len(media) == 1:
            msg = messages[0]
            if msg.photo:
                sent = await bot.send_photo(chat_id=TARGET_CHAT_ID, message_thread_id=TARGET_THREAD_ID, photo=msg.photo[-1].file_id, caption=formatted_text, parse_mode=ParseMode.HTML)
                sent_msg_id = sent.message_id
            elif msg.document:
                sent = await bot.send_document(chat_id=TARGET_CHAT_ID, message_thread_id=TARGET_THREAD_ID, document=msg.document.file_id, caption=formatted_text, parse_mode=ParseMode.HTML)
                sent_msg_id = sent.message_id
        elif len(media) > 1:
            sent_list = await bot.send_media_group(chat_id=TARGET_CHAT_ID, message_thread_id=TARGET_THREAD_ID, media=media)
            if sent_list:
                sent_msg_id = sent_list[0].message_id

        await first_msg_with_caption.answer("Сообщение опубликовано.")

        if len(parts) >= 3 and sent_msg_id:
            await register_or_update_task(parts[0], parts[1], parts[2], parts[3] if len(parts) >= 4 else "сложное", first_msg_with_caption.message_id, sent_msg_id, force_new=True)
    except Exception as e:
        await first_msg_with_caption.answer(f"Ошибка при публикации: {e}")

@dp.message(F.chat.type == "private")
async def handle_private_message(message: Message):
    if ALLOWED_USERS and message.from_user.id not in ALLOWED_USERS:
        await message.answer("Отказано в доступе.")
        return

    if message.document and message.document.file_name == "tasks.json":
        try:
            file = await bot.get_file(message.document.file_id)
            file_bytes = await bot.download_file(file.file_path)
            data = json.loads(file_bytes.read().decode('utf-8'))
            global tasks_db
            tasks_db = parse_tasks_json(data)
            await save_tasks()
            await message.answer(f"База успешно восстановлена! Загружено задач: {len(tasks_db)}")
            return
        except Exception as e:
            await message.answer(f"Ошибка при восстановлении файла: {e}")
            return

    if message.media_group_id:
        if message.media_group_id not in media_groups:
            media_groups[message.media_group_id] = []
            asyncio.create_task(process_media_group(message.media_group_id))
        media_groups[message.media_group_id].append(message)
        return

    caption_or_text = message.caption or message.text or ""
    parts = [p.strip() for p in caption_or_text.split('|')]
    
    if len(parts) >= 3:
        formatted_text = format_homework_text(parts[0], parts[1], parts[2])
    else:
        formatted_text = html.escape(caption_or_text)

    try:
        sent_msg_id = None
        if message.photo:
            sent = await bot.send_photo(
                chat_id=TARGET_CHAT_ID, 
                message_thread_id=TARGET_THREAD_ID, 
                photo=message.photo[-1].file_id, 
                caption=formatted_text, 
                parse_mode=ParseMode.HTML
            )
            sent_msg_id = sent.message_id
        elif message.document:
            sent = await bot.send_document(
                chat_id=TARGET_CHAT_ID, 
                message_thread_id=TARGET_THREAD_ID, 
                document=message.document.file_id, 
                caption=formatted_text, 
                parse_mode=ParseMode.HTML
            )
            sent_msg_id = sent.message_id
        else:
            if not caption_or_text:
                await message.answer("Ошибка ввода. Отредактируйте или отправьте через Mini App.")
                return
            sent = await bot.send_message(
                chat_id=TARGET_CHAT_ID, 
                message_thread_id=TARGET_THREAD_ID, 
                text=formatted_text, 
                parse_mode=ParseMode.HTML
            )
            sent_msg_id = sent.message_id

        if len(parts) >= 3 and sent_msg_id:
            await register_or_update_task(parts[0], parts[1], parts[2], parts[3] if len(parts) >= 4 else "сложное", message.message_id, sent_msg_id, force_new=True)

        await message.answer("Сообщение опубликовано.")
    except Exception as e:
        await message.answer(f"Ошибка при публикации: {e}")

@dp.edited_message(F.chat.type == "private")
async def handle_edited_private_message(message: Message):
    if ALLOWED_USERS and message.from_user.id not in ALLOWED_USERS:
        return

    caption_or_text = message.caption or message.text or ""
    if not caption_or_text:
        return

    parts = [p.strip() for p in caption_or_text.split('|')]
    if len(parts) < 3:
        return

    task_entry = next((t for t in tasks_db if t.get("user_msg_id") == message.message_id), None)
    sent_msg_id = task_entry["sent_msg_id"] if task_entry else 0
    formatted_text = format_homework_text(parts[0], parts[1], parts[2])

    try:
        if sent_msg_id and sent_msg_id != 0:
            if message.photo or message.document:
                await bot.edit_message_caption(chat_id=TARGET_CHAT_ID, message_id=sent_msg_id, caption=formatted_text, parse_mode=ParseMode.HTML)
            else:
                await bot.edit_message_text(chat_id=TARGET_CHAT_ID, message_id=sent_msg_id, text=formatted_text, parse_mode=ParseMode.HTML)

        await register_or_update_task(parts[0], parts[1], parts[2], parts[3] if len(parts) >= 4 else "сложное", message.message_id, sent_msg_id, force_new=False)
        await message.answer("Задание успешно сохранено в базу!")
    except Exception as e:
        await message.answer(f"Ошибка при сохранении: {e}")

# --- Напоминания ---

async def reminder_checker():
    global tasks_db
    while True:
        now_msk = datetime.now(MSK_TZ)

        for task in tasks_db:
            rem_dt = task["reminder_dt"]
            if isinstance(rem_dt, str):
                rem_dt = datetime.fromisoformat(rem_dt)

            if not task["reminded"] and now_msk >= rem_dt:
                subject_esc = html.escape(task['subject'])
                task_esc = html.escape(task['task'])
                deadline_esc = html.escape(task['deadline_str'])

                text = (
                    f"<b>НАПОМИНАНИЕ О ДЕДЛАЙНЕ</b>\n\n"
                    f"<b>Предмет:</b> {subject_esc}\n"
                    f"<b>Задание:</b> {task_esc}\n"
                    f"<b>Срок:</b> <u>{deadline_esc}</u>"
                )
                try:
                    await bot.send_message(chat_id=TARGET_CHAT_ID, message_thread_id=TARGET_THREAD_ID, text=text, parse_mode=ParseMode.HTML)
                    task["reminded"] = True
                    await save_tasks()
                except Exception as e:
                    logging.error(f"Ошибка при отправке напоминания: {e}")

        initial_count = len(tasks_db)
        cleaned_db = []
        for t in tasks_db:
            dl = t["deadline_dt"]
            if isinstance(dl, str):
                dl = datetime.fromisoformat(dl)
            if now_msk <= (dl + timedelta(days=1)):
                cleaned_db.append(t)

        tasks_db = cleaned_db
        if len(tasks_db) < initial_count:
            await save_tasks()

        await asyncio.sleep(60)

async def set_bot_commands():
    commands = [
        BotCommand(command="start", description="Главное меню"),
        BotCommand(command="tasks", description="Список предстоящих дедлайнов"),
        BotCommand(command="subject", description="Задания по конкретному предмету"),
        BotCommand(command="add", description="Добавить домашнее задание")
    ]
    await bot.set_my_commands(commands)

async def main():
    global main_loop
    main_loop = asyncio.get_running_loop()

    # Проверяем постоянное хранилище при старте, не блокируя event loop бота.
    try:
        startup_subjects = await asyncio.to_thread(load_subjects_from_github)
        logging.info("GitHub: проверка при запуске пройдена; subjects.json доступен; предметов: %d", len(startup_subjects))
    except Exception:
        logging.exception("GitHub: проверка subjects.json при запуске НЕ пройдена")

    await set_bot_commands()
    await restore_tasks_from_telegram()
    asyncio.create_task(reminder_checker())
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
