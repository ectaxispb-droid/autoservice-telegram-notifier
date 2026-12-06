import hashlib
import hmac
import html
import json
import os
import secrets
import sqlite3
import time
from datetime import datetime
import urllib.error
import urllib.request
from contextlib import contextmanager
from typing import Optional
from urllib.parse import quote, urlencode

from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field


def required_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Не задана обязательная переменная окружения: {name}")
    return value


BOT_TOKEN = required_env("TELEGRAM_BOT_TOKEN")
API_SECRET = required_env("NOTIFIER_API_SECRET")
WEBHOOK_SECRET = required_env("TELEGRAM_WEBHOOK_SECRET")
AUTOSERVICE_API_URL = os.getenv("AUTOSERVICE_API_URL", "").rstrip("/")
BOT_USERNAME = os.getenv(
    "TELEGRAM_BOT_USERNAME",
    "expressautomaster24_bot",
).lstrip("@")
DB_PATH = os.getenv("DATABASE_PATH", "/app/data/notifier.sqlite3")

app = FastAPI(title="Autoservice Telegram Notifier")


@contextmanager
def db():
    directory = os.path.dirname(os.path.abspath(DB_PATH))
    os.makedirs(directory, exist_ok=True)

    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS link_codes (
                code_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS subscriptions (
                user_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                chat_id TEXT NOT NULL,
                linked_at INTEGER NOT NULL,
                PRIMARY KEY (user_id, chat_id)
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_subscriptions_tenant
            ON subscriptions(tenant_id)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_states (
                chat_id TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                state_json TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        conn.commit()
        yield conn
    finally:
        conn.close()


def autoservice_request(method: str, path: str, username: str, payload=None):
    """Вызов API сайта; база сайта из notifier не используется."""
    if not AUTOSERVICE_API_URL:
        raise RuntimeError("Не задан AUTOSERVICE_API_URL")

    data = dict(payload or {})
    data["telegram_username"] = username.lstrip("@").lower()

    url = f"{AUTOSERVICE_API_URL}{path}"
    headers = {
        "Authorization": f"Bearer {API_SECRET}",
        "Content-Type": "application/json",
    }

    if method.upper() == "GET":
        url += ("&" if "?" in url else "?") + urlencode(data)
        body = None
    else:
        body = json.dumps(data).encode("utf-8")

    request = urllib.request.Request(
        url,
        data=body,
        headers=headers,
        method=method.upper(),
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8")[:400]
        except Exception:
            detail = ""
        raise RuntimeError(f"Сайт вернул HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError("Не удалось связаться с API сайта") from exc


def telegram(method: str, payload: dict):
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            result = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError("Telegram API недоступен") from exc

    if not result.get("ok"):
        raise RuntimeError("Telegram отклонил запрос")
    return result.get("result")


def bot_reply(chat_id, text: str, keyboard=None):
    payload = {"chat_id": chat_id, "text": text}
    if keyboard:
        payload["reply_markup"] = keyboard
    telegram("sendMessage", payload)


def edit_message(chat_id, message_id, text: str, keyboard=None):
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
    }
    if keyboard:
        payload["reply_markup"] = keyboard
    telegram("editMessageText", payload)


def answer_callback(callback_id, text=""):
    telegram(
        "answerCallbackQuery",
        {"callback_query_id": callback_id, "text": text[:190]},
    )


def main_menu():
    return {
        "keyboard": [
            [{"text": "Мои записи"}, {"text": "Создать запись"}],
            [{"text": "Каталог"}, {"text": "Добавить позицию"}],
            [{"text": "Закрыть заказ"}, {"text": "Помощь"}],
            [{"text": "Отмена"}],
        ],
        "resize_keyboard": True,
    }


def inline_rows(items, prefix, label_func, limit=40):
    rows = []
    for item in items[:limit]:
        button_text = str(label_func(item))[:60]
        rows.append(
            [{
                "text": button_text,
                "callback_data": f"{prefix}:{item['id']}",
            }]
        )
    return {"inline_keyboard": rows}


def save_state(chat_id, username, state):
    with db() as conn:
        conn.execute(
            """
            INSERT INTO bot_states(chat_id, username, state_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                username=excluded.username,
                state_json=excluded.state_json,
                updated_at=excluded.updated_at
            """,
            (
                str(chat_id),
                username,
                json.dumps(state, ensure_ascii=False),
                int(time.time()),
            ),
        )
        conn.commit()


def get_state(chat_id):
    with db() as conn:
        row = conn.execute(
            "SELECT username, state_json FROM bot_states WHERE chat_id=?",
            (str(chat_id),),
        ).fetchone()
    if not row:
        return None
    try:
        return row["username"], json.loads(row["state_json"])
    except (TypeError, json.JSONDecodeError):
        clear_state(chat_id)
        return None


def clear_state(chat_id):
    with db() as conn:
        conn.execute("DELETE FROM bot_states WHERE chat_id=?", (str(chat_id),))
        conn.commit()


def command_error(exc: Exception) -> str:
    return html.escape(str(exc)[:400] or "Операция не выполнена.")


def verify_authorization(authorization: Optional[str]):
    expected = "Bearer " + API_SECRET
    if not authorization or not hmac.compare_digest(authorization, expected):
        raise HTTPException(status_code=401, detail="unauthorized")


class LinkRequest(BaseModel):
    user_id: str = Field(min_length=1, max_length=128)
    tenant_id: str = Field(min_length=1, max_length=128)


class EventRequest(BaseModel):
    tenant_id: str = Field(min_length=1, max_length=128)
    event_type: str = Field(min_length=1, max_length=64)
    event_id: str = Field(default="", max_length=128)
    starts_at: str = Field(default="", max_length=80)
    vehicle: str = Field(default="", max_length=160)
    description: str = Field(default="", max_length=500)
    client_name: str = Field(default="", max_length=200)
    client_phone: str = Field(default="", max_length=40)
    amount: Optional[float] = None
    appointment_url: str = Field(default="", max_length=500)
    comment: str = Field(default="", max_length=3500)
    author: str = Field(default="", max_length=100)
    event_id_display: str = Field(default="", max_length=128)


def build_event_message(item: EventRequest) -> str:
    def esc(value):
        return html.escape(str(value or ""), quote=True)

    if item.event_type == "appointment_comment":
        lines = ["<b>📝 Новый комментарий к заказ-наряду №" + esc(item.event_id_display) + "</b>"]
        if item.author:
            lines.append("<b>Автор:</b> " + esc(item.author))
        if item.vehicle:
            lines.append("<b>Автомобиль:</b> " + esc(item.vehicle))
        if item.comment:
            lines.append("<b>Комментарий:</b>\n" + esc(item.comment))
        if item.appointment_url:
            lines.append('<a href="' + esc(item.appointment_url) + '">Открыть заказ-наряд</a>')
        return "\n".join(lines)

    titles = {
        "new": "🆕 Создана запись",
        "created": "🆕 Создана запись",
        "appointment_created": "🆕 Создана запись",
        "updated": "✏️ Запись изменена",
        "appointment_updated": "✏️ Запись изменена",
        "cancelled": "❌ Запись отменена",
        "appointment_cancelled": "❌ Запись отменена",
        "completed": "✅ Заказ выполнен",
        "done": "✅ Заказ выполнен",
        "appointment_completed": "✅ Заказ выполнен",
        "appointment_done": "✅ Заказ выполнен",
        "order_completed": "✅ Заказ выполнен",
        "order_done": "✅ Заказ выполнен",
        "order_created": "🆕 Создан заказ-наряд",
    }

    lines = [
        f"<b>{esc(titles.get(item.event_type, item.event_type))}</b>"
    ]
    for label, value in (
        ("Время", item.starts_at),
        ("Автомобиль", item.vehicle),
        ("Клиент", item.client_name),
        ("Телефон", item.client_phone),
        ("Описание", item.description),
    ):
        if value:
            lines.append(f"<b>{label}:</b> {esc(value)}")

    if item.amount is not None:
        lines.append(f"<b>Сумма:</b> {esc(item.amount)} ₽")

    if item.appointment_url:
        lines.append(
            f'<a href="{esc(item.appointment_url)}">Открыть запись</a>'
        )
    return "\n".join(lines)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/api/link")
def create_link(
    item: LinkRequest,
    authorization: Optional[str] = Header(default=None),
):
    verify_authorization(authorization)
    code = secrets.token_urlsafe(24)
    code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
    now = int(time.time())
    expires_at = now + 24 * 60 * 60

    with db() as conn:
        conn.execute("DELETE FROM link_codes WHERE expires_at < ?", (now,))
        conn.execute(
            """
            INSERT INTO link_codes(
                code_hash, user_id, tenant_id, created_at, expires_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (code_hash, item.user_id, item.tenant_id, now, expires_at),
        )
        conn.commit()

    link = f"https://t.me/{BOT_USERNAME}?start={quote(code, safe='')}"
    return {"url": link, "link": link, "expires_at": expires_at}


@app.get("/api/link/{user_id}")
def check_link(
    user_id: str,
    authorization: Optional[str] = Header(default=None),
):
    verify_authorization(authorization)
    with db() as conn:
        rows = conn.execute(
            """
            SELECT tenant_id, chat_id, linked_at FROM subscriptions
            WHERE user_id=? ORDER BY linked_at DESC
            """,
            (user_id,),
        ).fetchall()

    return {
        "linked": bool(rows),
        "subscriptions": [
            {
                "tenant_id": row["tenant_id"],
                "chat_id": row["chat_id"],
                "linked_at": row["linked_at"],
            }
            for row in rows
        ],
    }


@app.delete("/api/link/{user_id}")
def delete_link(
    user_id: str,
    authorization: Optional[str] = Header(default=None),
):
    verify_authorization(authorization)
    with db() as conn:
        cursor = conn.execute(
            "DELETE FROM subscriptions WHERE user_id=?", (user_id,)
        )
        conn.commit()
    return {"ok": True, "deleted": cursor.rowcount}


def list_appointments(username, open_only=False):
    result = autoservice_request(
        "GET", "/api/bot/appointments", username
    )
    appointments = result.get("appointments", [])
    if open_only:
        closed_statuses = {
            "done", "completed", "complete",
            "cancelled", "canceled", "closed",
        }
        appointments = [
            ap for ap in appointments
            if str(ap.get("status", "")).strip().lower() not in closed_statuses
        ]
    return appointments


def russian_status(status):
    value = str(status or "").strip().lower()
    labels = {
        "new": "🆕 Новая",
        "created": "🆕 Новая",
        "pending": "⏳ Ожидает",
        "confirmed": "📅 Подтверждена",
        "scheduled": "📅 Запланирована",
        "in_progress": "🔧 В работе",
        "in progress": "🔧 В работе",
        "working": "🔧 В работе",
        "done": "✅ Выполнен",
        "completed": "✅ Выполнен",
        "complete": "✅ Выполнен",
        "closed": "✅ Закрыт",
        "cancelled": "❌ Отменена",
        "canceled": "❌ Отменена",
        "cancel": "❌ Отменена",
    }
    return labels.get(value, f"❔ {status or 'Не указан'}")


def show_appointments(chat_id, username, purpose):
    appointments = list_appointments(
        username, open_only=(purpose == "addappt")
    )
    if not appointments:
        bot_reply(chat_id, "Записей не найдено.", main_menu())
        return

    keyboard = inline_rows(
        appointments,
        purpose,
        lambda ap: (
            f"#{ap.get('id')} · {ap.get('start', 'без даты')} · "
            f"{ap.get('client', 'клиент')} · {ap.get('vehicle', '')}"
        ),
    )
    bot_reply(chat_id, "Выберите запись:", keyboard)


def start_create(chat_id, username):
    save_state(
        chat_id,
        username,
        {"flow": "create", "step": "client_name", "data": {}},
    )
    bot_reply(chat_id, "Создание записи.\nВведите имя клиента:", main_menu())


def continue_create(chat_id, username, state, text):
    data = state.get("data", {})
    step = state.get("step")
    value = text.strip()

    if step == "client_name":
        if not value:
            bot_reply(chat_id, "Имя клиента не должно быть пустым. Для отмены — /cancel.")
            return
        data["client_name"] = value[:200]
        state.update(step="phone", data=data)
        save_state(chat_id, username, state)
        bot_reply(chat_id, "Введите телефон клиента. Для отмены — /cancel.")
        return

    if step == "phone":
        if not value:
            bot_reply(chat_id, "Телефон не должен быть пустым. Для отмены — /cancel.")
            return
        data["phone"] = value[:30]
        state.update(step="start", data=data)
        save_state(chat_id, username, state)
        bot_reply(chat_id, "Введите дату и время в формате ДД.ММ.ГГГГ ЧЧ:ММ, например 07.12.2026 10:30. Для отмены — /cancel.")
        return

    if step == "start":
        try:
            start_dt = datetime.strptime(value, "%d.%m.%Y %H:%M")
        except ValueError:
            bot_reply(chat_id, "Неверный формат. Используйте ДД.ММ.ГГГГ ЧЧ:ММ, например 07.12.2026 10:30.")
            return
        if start_dt <= datetime.now():
            bot_reply(chat_id, "Дата и время должны быть в будущем. Введите дату ещё раз.")
            return
        data["start"] = start_dt.isoformat(timespec="minutes")
        state.update(step="make", data=data)
        save_state(chat_id, username, state)
        bot_reply(chat_id, "Введите марку автомобиля или отправьте «—».")
        return

    if step in ("make", "model", "plate"):
        data[step] = "" if value in ("—", "-") else value[:50]
        next_step = {"make": "model", "model": "plate", "plate": "duration"}[step]
        prompt = {
            "model": "Введите модель автомобиля или отправьте «—».",
            "plate": "Введите номер автомобиля или отправьте «—».",
            "duration": "Введите длительность в минутах (15–600), или 60 для стандартного часа.",
        }[next_step]
        state.update(step=next_step, data=data)
        save_state(chat_id, username, state)
        bot_reply(chat_id, prompt)
        return

    if step == "duration":
        try:
            duration = 60 if value in ("", "—", "-") else int(value)
            if not 15 <= duration <= 600:
                raise ValueError
        except ValueError:
            bot_reply(chat_id, "Укажите число от 15 до 600 минут (или 60).")
            return
        data["duration"] = duration
        try:
            posts_result = autoservice_request("GET", "/api/bot/posts", username)
            posts = posts_result.get("posts", [])
        except RuntimeError as exc:
            bot_reply(chat_id, f"Не удалось загрузить посты: {command_error(exc)}", main_menu())
            return
        if not posts:
            clear_state(chat_id)
            bot_reply(chat_id, "Нет доступных активных постов.", main_menu())
            return
        state.update(step="choose_post", data=data)
        save_state(chat_id, username, state)
        bot_reply(chat_id, "Выберите пост для записи:", inline_rows(posts, "createpost", lambda p: p.get("name", f"Пост {p['id']}")))
        return

    clear_state(chat_id)
    bot_reply(chat_id, "Сценарий сброшен. Начните заново через меню.", main_menu())


def handle_callback(callback):
    callback_id = callback.get("id")
    message = callback.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    message_id = message.get("message_id")
    sender = callback.get("from") or {}
    username = (sender.get("username") or "").lstrip("@").lower()
    data = callback.get("data", "")

    if not chat_id or not username:
        answer_callback(callback_id, "Нужен Telegram username.")
        return

    try:
        if data.startswith("comment:"):
            appointment_id = int(data.split(":", 1)[1])
            save_state(chat_id, username, {"flow": "comment_reply", "appointment_id": appointment_id})
            answer_callback(callback_id, "Напишите ответ сообщением боту")
            bot_reply(chat_id, f"Введите комментарий к заказ-наряду №{appointment_id}. Для отмены — /cancel")
            return

        if data.startswith("createpost:"):
            current = get_state(chat_id)
            if not current:
                answer_callback(callback_id, "Сценарий устарел. Начните заново.")
                return
            stored_username, state = current
            if stored_username != username or state.get("step") != "choose_post":
                answer_callback(callback_id, "Сценарий устарел.")
                return

            post_id = int(data.split(":", 1)[1])
            form = state["data"]
            payload = {
                "client_name": form["client_name"],
                "phone": form["phone"],
                "start": form["start"],
                "duration": form.get("duration", 60),
                "make": form.get("make", ""),
                "model": form.get("model", ""),
                "plate": form.get("plate", ""),
                "post_id": post_id,
            }
            autoservice_request(
                "POST", "/api/bot/appointments", username, payload
            )
            clear_state(chat_id)
            answer_callback(callback_id, "Запись создана")
            if message_id:
                edit_message(chat_id, message_id, "Запись успешно создана.")
            return

        if data.startswith("addappt:"):
            appointment_id = int(data.split(":", 1)[1])
            result = autoservice_request(
                "GET", "/api/bot/catalog?kind=all", username
            )
            services = result.get("services", [])
            parts = result.get("parts", [])
            entries = [
                dict(x, kind="service") for x in services[:25]
            ] + [
                dict(x, kind="part") for x in parts[:25]
            ]
            if not entries:
                answer_callback(callback_id, "Каталог пуст.")
                return

            save_state(
                chat_id,
                username,
                {"flow": "additem", "step": "choose_item",
                 "appointment_id": appointment_id, "items": entries},
            )
            rows = []
            for item in entries[:40]:
                rows.append([{
                    "text": (
                        f"{'Услуга' if item['kind'] == 'service' else 'Товар'}: "
                        f"{item.get('name', 'Позиция')} · {item.get('price', 0)} ₽"
                    )[:60],
                    "callback_data": f"item:{item['kind']}:{item['id']}",
                }])
            answer_callback(callback_id)
            bot_reply(chat_id, "Выберите позицию:", {"inline_keyboard": rows})
            return

        if data.startswith("item:"):
            current = get_state(chat_id)
            if not current:
                answer_callback(callback_id, "Сценарий устарел.")
                return
            stored_username, state = current
            if stored_username != username or state.get("flow") != "additem":
                answer_callback(callback_id, "Сценарий устарел.")
                return
            _, kind, item_id = data.split(":", 2)
            appointment_id = int(state["appointment_id"])
            autoservice_request(
                "POST",
                f"/api/bot/appointments/{appointment_id}/items",
                username,
                {"kind": kind, "id": int(item_id), "qty": 1},
            )
            clear_state(chat_id)
            answer_callback(callback_id, "Позиция добавлена")
            bot_reply(
                chat_id,
                f"Позиция добавлена в запись #{appointment_id}.",
                main_menu(),
            )
            return

        if data.startswith("closeappt:"):
            appointment_id = int(data.split(":", 1)[1])
            save_state(
                chat_id,
                username,
                {"flow": "close", "step": "payment",
                 "appointment_id": appointment_id},
            )
            answer_callback(callback_id)
            bot_reply(
                chat_id,
                "Отправьте цель оплаты, например cashbox:1 или mechanic:5:",
                main_menu(),
            )
            return

        answer_callback(callback_id, "Неизвестное действие.")
    except (RuntimeError, ValueError, TypeError) as exc:
        answer_callback(callback_id, "Не удалось выполнить действие.")
        bot_reply(
            chat_id,
            f"Операция не выполнена: {command_error(exc)}",
            main_menu(),
        )


@app.post("/telegram/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: Optional[str] = Header(default=None),
):
    if (
        not x_telegram_bot_api_secret_token
        or not hmac.compare_digest(
            x_telegram_bot_api_secret_token, WEBHOOK_SECRET
        )
    ):
        raise HTTPException(status_code=403, detail="forbidden")

    try:
        update = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid_json") from exc

    callback = update.get("callback_query")
    if callback:
        handle_callback(callback)
        return {"ok": True}

    message = update.get("message") or {}
    text = message.get("text", "")
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    chat_id = chat.get("id")
    username = (sender.get("username") or "").lstrip("@").lower()

    if not chat_id or not isinstance(text, str):
        return {"ok": True}

    parts = text.strip().split(maxsplit=1)
    command = parts[0].split("@", 1)[0] if parts else ""
    argument = parts[1].strip() if len(parts) == 2 else ""

    if command == "/start":
        reply = "Ссылка подключения недействительна или устарела."
        if argument:
            code_hash = hashlib.sha256(argument.encode()).hexdigest()
            now = int(time.time())
            with db() as conn:
                row = conn.execute(
                    """
                    SELECT user_id, tenant_id FROM link_codes
                    WHERE code_hash=? AND expires_at>=?
                    """,
                    (code_hash, now),
                ).fetchone()
                if row:
                    conn.execute(
                        """
                        INSERT INTO subscriptions(user_id, tenant_id, chat_id, linked_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(user_id, chat_id) DO UPDATE SET
                            tenant_id=excluded.tenant_id,
                            linked_at=excluded.linked_at
                        """,
                        (row["user_id"], row["tenant_id"], str(chat_id), now),
                    )
                    conn.execute(
                        "DELETE FROM link_codes WHERE code_hash=?",
                        (code_hash,),
                    )
                    conn.commit()
                    reply = "Уведомления подключены. Используйте меню ниже."
        bot_reply(chat_id, reply, main_menu())
        return {"ok": True}

    if command in ("/cancel", "/stop") or text.strip() == "Отмена":
        clear_state(chat_id)
        bot_reply(chat_id, "Действие отменено. Выберите команду в меню.", main_menu())
        return {"ok": True}

    if command == "/menu":
        bot_reply(chat_id, "Текущий сценарий сохранён. Для отмены отправьте /cancel.", main_menu())
        return {"ok": True}

    if command in ("/help", "Помощь"):
        bot_reply(
            chat_id,
            "Выберите действие в меню. Для создания записи бот запросит "
            "данные клиента и автомобиля, затем предложит выбрать пост.",
            main_menu(),
        )
        return {"ok": True}

    if not username:
        bot_reply(
            chat_id,
            "Укажите username в настройках Telegram, затем повторите команду.",
            main_menu(),
        )
        return {"ok": True}

    # Команды меню не должны приниматься за значения полей сценария.
    menu_actions = {"Мои записи", "Создать запись", "Каталог", "Добавить позицию", "Закрыть заказ"}
    if text.strip() in menu_actions:
        clear_state(chat_id)
        if text.strip() != "Создать запись":
            bot_reply(chat_id, "Предыдущий незавершённый сценарий отменён.", main_menu())

    try:
        current = get_state(chat_id)
        if current:
            stored_username, state = current
            if stored_username == username and state.get("flow") == "comment_reply":
                if not text.strip():
                    bot_reply(chat_id, "Комментарий пуст. Отправьте текст или /cancel.")
                    return {"ok": True}
                appointment_id = int(state["appointment_id"])
                autoservice_request("POST", f"/api/bot/appointments/{appointment_id}/comments",
                                    username, {"text": text.strip()[:2000]})
                clear_state(chat_id)
                bot_reply(chat_id, f"Комментарий добавлен к заказ-наряду №{appointment_id}.", main_menu())
                return {"ok": True}
            if stored_username != username:
                clear_state(chat_id)
                current = None
            elif state.get("flow") == "create":
                continue_create(chat_id, username, state, text)
                return {"ok": True}
            elif state.get("flow") == "close" and state.get("step") == "payment":
                target = text.strip()
                if not (
                    target.startswith("cashbox:")
                    or target.startswith("mechanic:")
                ):
                    bot_reply(
                        chat_id,
                        "Неверный формат. Пример: cashbox:1 или mechanic:5",
                    )
                    return {"ok": True}
                appointment_id = int(state["appointment_id"])
                autoservice_request(
                    "POST",
                    f"/api/bot/appointments/{appointment_id}/close",
                    username,
                    {"payment_target": target},
                )
                clear_state(chat_id)
                bot_reply(
                    chat_id,
                    f"Заказ #{appointment_id} закрыт.",
                    main_menu(),
                )
                return {"ok": True}

        if text == "Мои записи":
            appointments = list_appointments(username, open_only=True)
            if not appointments:
                bot_reply(chat_id, "Записей не найдено.", main_menu())
            else:
                for ap in appointments[:20]:
                    bot_reply(
                        chat_id,
                        "\n".join([
                            f"Запись #{ap.get('id', '—')}",
                            f"Статус: {russian_status(ap.get('status'))}",
                            f"Время: {ap.get('start', '—')}",
                            f"Клиент: {ap.get('client', '—')}",
                            f"Автомобиль: {ap.get('vehicle', '—')}",
                            f"Сумма: {ap.get('total', 0)} ₽",
                        ]),
                        main_menu(),
                    )
            return {"ok": True}

        if text == "Создать запись":
            start_create(chat_id, username)
            return {"ok": True}

        if text == "Добавить позицию":
            show_appointments(chat_id, username, "addappt")
            return {"ok": True}

        if text == "Закрыть заказ":
            show_appointments(chat_id, username, "closeappt")
            return {"ok": True}

        if text == "Каталог":
            result = autoservice_request(
                "GET", "/api/bot/catalog?kind=all", username
            )
            lines = ["Услуги:"]
            lines.extend(
                f"{x.get('name')} — {x.get('price', 0)} ₽"
                for x in result.get("services", [])[:30]
            )
            lines.append("\nТовары:")
            lines.extend(
                f"{x.get('name')} — {x.get('price', 0)} ₽"
                for x in result.get("parts", [])[:30]
            )
            bot_reply(chat_id, "\n".join(lines)[:3800], main_menu())
            return {"ok": True}

        bot_reply(
            chat_id,
            "Выберите действие в меню или отправьте /help.",
            main_menu(),
        )
    except (RuntimeError, ValueError, TypeError) as exc:
        bot_reply(
            chat_id,
            f"Операция не выполнена: {command_error(exc)}",
            main_menu(),
        )

    return {"ok": True}


@app.post("/api/events")
def notify_event(
    item: EventRequest,
    authorization: Optional[str] = Header(default=None),
):
    verify_authorization(authorization)
    message = build_event_message(item)

    with db() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT chat_id FROM subscriptions WHERE tenant_id=?
            """,
            (item.tenant_id,),
        ).fetchall()

    sent = 0
    failed = 0
    for row in rows:
        try:
            telegram(
                "sendMessage",
                {
                    "chat_id": row["chat_id"],
                    "text": message,
                    "parse_mode": "HTML",
                    **({"reply_markup": {"inline_keyboard": [[{"text": "Ответить комментарием", "callback_data": f"comment:{item.event_id_display}"}]]}} if item.event_type == "appointment_comment" and item.event_id_display.isdigit() else {}),
                },
            )
            sent += 1
        except RuntimeError:
            failed += 1

    if failed and not sent:
        raise HTTPException(
            status_code=502,
            detail="telegram_delivery_failed",
        )

    return {"ok": True, "sent": sent, "failed": failed}


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "3000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
