import hashlib
import hmac
import html
import json
import os
import secrets
import sqlite3
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from typing import Optional
from urllib.parse import quote, urlparse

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
        conn.commit()
        yield conn
    finally:
        conn.close()

def autoservice_request(method: str, path: str, username: str, payload=None):
    """Вызов Flask API сайта. К базе сайта notifier не подключается."""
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
        from urllib.parse import urlencode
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
            detail = exc.read().decode("utf-8")[:500]
        except Exception:
            detail = ""
        raise RuntimeError(f"Сайт вернул HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError("Не удалось связаться с API сайта") from exc


def bot_reply(chat_id: int, text: str, keyboard=None):
    payload = {"chat_id": chat_id, "text": text}
    if keyboard:
        payload["reply_markup"] = keyboard
    telegram("sendMessage", payload)


def main_menu():
    return {
        "keyboard": [
            [{"text": "Мои записи"}, {"text": "Каталог"}],
            [{"text": "Добавить позицию"}, {"text": "Закрыть заказ"}],
            [{"text": "Помощь"}],
        ],
        "resize_keyboard": True,
    }


def command_error(exc: Exception) -> str:
    # Не отправляем пользователю traceback или секреты.
    text = str(exc)
    return html.escape(text[:500] or "Операция не выполнена.")
def telegram(method: str, payload: dict) -> None:
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            result = json.loads(response.read().decode("utf-8"))
    except (
        urllib.error.URLError,
        TimeoutError,
        json.JSONDecodeError,
    ) as exc:
        raise RuntimeError("Telegram API недоступен") from exc

    if not result.get("ok"):
        raise RuntimeError("Telegram отклонил запрос")


def verify_authorization(authorization: Optional[str]) -> None:
    expected = "Bearer " + API_SECRET

    if not authorization or not hmac.compare_digest(
        authorization,
        expected,
    ):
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
        conn.execute(
            "DELETE FROM link_codes WHERE expires_at < ?",
            (now,),
        )
        conn.execute(
            """
            INSERT INTO link_codes (
                code_hash, user_id, tenant_id, created_at, expires_at
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                code_hash,
                item.user_id,
                item.tenant_id,
                now,
                expires_at,
            ),
        )
        conn.commit()

    link = f"https://t.me/{BOT_USERNAME}?start={quote(code, safe='')}"
    return {
        "url": link,
        "link": link,
        "expires_at": expires_at,
    }


@app.get("/api/link/{user_id}")
def check_link(
    user_id: str,
    authorization: Optional[str] = Header(default=None),
):
    verify_authorization(authorization)

    with db() as conn:
        rows = conn.execute(
            """
            SELECT tenant_id, chat_id, linked_at
            FROM subscriptions
            WHERE user_id = ?
            ORDER BY linked_at DESC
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
            "DELETE FROM subscriptions WHERE user_id = ?",
            (user_id,),
        )
        conn.commit()

    return {
        "ok": True,
        "deleted": cursor.rowcount,
    }


@app.post("/telegram/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: Optional[str] = Header(default=None),
):
    if (
        not x_telegram_bot_api_secret_token
        or not hmac.compare_digest(
            x_telegram_bot_api_secret_token,
            WEBHOOK_SECRET,
        )
    ):
        raise HTTPException(status_code=403, detail="forbidden")

    try:
        update = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid_json") from exc

    message = update.get("message") or {}
    text = message.get("text", "")
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    chat_id = chat.get("id")
    username = sender.get("username")

    if not chat_id or not isinstance(text, str):
        return {"ok": True}

    parts = text.strip().split(maxsplit=1)
    command = parts[0].split("@", 1)[0] if parts else ""
    argument = parts[1].strip() if len(parts) == 2 else ""

    # Сохраняем текущий сценарий подключения по одноразовой ссылке.
    if command == "/start":
        reply = "Ссылка подключения недействительна или устарела."

        if argument:
            code_hash = hashlib.sha256(argument.encode("utf-8")).hexdigest()
            now = int(time.time())

            with db() as conn:
                row = conn.execute(
                    """
                    SELECT user_id, tenant_id
                    FROM link_codes
                    WHERE code_hash = ? AND expires_at >= ?
                    """,
                    (code_hash, now),
                ).fetchone()

                if row:
                    conn.execute(
                        """
                        INSERT INTO subscriptions (
                            user_id, tenant_id, chat_id, linked_at
                        )
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(user_id, chat_id) DO UPDATE SET
                            tenant_id = excluded.tenant_id,
                            linked_at = excluded.linked_at
                        """,
                        (row["user_id"], row["tenant_id"], str(chat_id), now),
                    )
                    conn.execute(
                        "DELETE FROM link_codes WHERE code_hash = ?",
                        (code_hash,),
                    )
                    conn.commit()
                    reply = (
                        "? Уведомления подключены.\n"
                        "Для команд сайта используйте меню ниже."
                    )

        try:
            bot_reply(chat_id, reply, main_menu())
        except RuntimeError:
            pass
        return {"ok": True}

    if command in ("/help", "Помощь"):
        bot_reply(
            chat_id,
            "Команды сайта доступны после подключения уведомлений "
            "по ссылке из личного кабинета. Для записи и каталога "
            "сайт проверяет ваш Telegram username, роль и организацию.",
            main_menu(),
        )
        return {"ok": True}

    # Не допускаем вызовы API сайта без Telegram username.
    if not username:
        bot_reply(
            chat_id,
            "Укажите username в настройках Telegram, затем повторите команду.",
            main_menu(),
        )
        return {"ok": True}

    username = username.lstrip("@").lower()

    try:
        if text == "Мои записи":
            result = autoservice_request(
                "GET",
                "/api/bot/appointments",
                username,
            )
            appointments = result.get("appointments", [])
            if not appointments:
                bot_reply(chat_id, "Записей не найдено.", main_menu())
                return {"ok": True}

            for ap in appointments[:20]:
                lines = [
                    f"Запись #{ap.get('id', '—')}",
                    f"Статус: {ap.get('status', '—')}",
                    f"Время: {ap.get('start', '—')}",
                    f"Клиент: {ap.get('client', '—')}",
                    f"Автомобиль: {ap.get('vehicle', '—')}",
                    f"Сумма: {ap.get('total', 0)} ₽",
                ]
                bot_reply(chat_id, "\n".join(lines), main_menu())
            return {"ok": True}

        if text == "Каталог":
            result = autoservice_request(
                "GET",
                "/api/bot/catalog?kind=all",
                username,
            )
            lines = ["Услуги:"]
            lines.extend(
                f"#{x.get('id')} {x.get('name')} — {x.get('price', 0)} ₽"
                for x in result.get("services", [])[:30]
            )
            lines.append("\nТовары:")
            lines.extend(
                f"#{x.get('id')} {x.get('name')} — {x.get('price', 0)} ₽"
                for x in result.get("parts", [])[:30]
            )
            bot_reply(chat_id, "\n".join(lines)[:3800], main_menu())
            return {"ok": True}

        if text == "Добавить позицию":
            bot_reply(
                chat_id,
                "Добавление позиции: отправьте одной строкой "
                "ID_ЗАПИСИ тип ID_ПОЗИЦИИ количество.\n"
                "Тип: service или part.\n"
                "Пример: 123 service 12 1\n\n"
                "Для произвольной позиции используйте:\n"
                "ID_ЗАПИСИ custom_service название | цена\n"
                "Пример: 123 custom_service Диагностика | 1500",
                main_menu(),
            )
            return {"ok": True}

        # Однострочная команда добавления позиции из каталога.
        if text[:1].isdigit():
            fields = text.split(maxsplit=3)
            if len(fields) == 4 and fields[1] in ("service", "part"):
                appointment_id = int(fields[0])
                item_id = int(fields[2])
                qty = int(fields[3])
                result = autoservice_request(
                    "POST",
                    f"/api/bot/appointments/{appointment_id}/items",
                    username,
                    {
                        "kind": fields[1],
                        "id": item_id,
                        "qty": qty,
                    },
                )
                bot_reply(
                    chat_id,
                    f"Позиция добавлена в запись #{appointment_id}.",
                    main_menu(),
                )
                return {"ok": True}

            # Произвольная услуга: ID custom_service название | цена
            if len(fields) >= 3 and fields[1] == "custom_service":
                appointment_id = int(fields[0])
                if "|" not in fields[2]:
                    bot_reply(
                        chat_id,
                        "Формат: ID custom_service Название | Цена",
                        main_menu(),
                    )
                    return {"ok": True}
                name, price = fields[2].rsplit("|", 1)
                autoservice_request(
                    "POST",
                    f"/api/bot/appointments/{appointment_id}/items",
                    username,
                    {
                        "kind": "custom_service",
                        "name": name.strip(),
                        "price": float(price.strip().replace(",", ".")),
                        "qty": 1,
                    },
                )
                bot_reply(
                    chat_id,
                    f"Произвольная услуга добавлена в запись #{appointment_id}.",
                    main_menu(),
                )
                return {"ok": True}

        if text == "Закрыть заказ":
            bot_reply(
                chat_id,
                "Отправьте: ID_ЗАПИСИ цель_оплаты\n"
                "Примеры: 123 cashbox:1 или 123 mechanic:5",
                main_menu(),
            )
            return {"ok": True}

        # Закрытие: строка вида "123 cashbox:1" или "123 mechanic:5".
        if len(parts) == 2 and parts[0].isdigit() and (
            parts[1].startswith("cashbox:")
            or parts[1].startswith("mechanic:")
        ):
            appointment_id = int(parts[0])
            result = autoservice_request(
                "POST",
                f"/api/bot/appointments/{appointment_id}/close",
                username,
                {"payment_target": parts[1]},
            )
            bot_reply(
                chat_id,
                f"Заказ #{appointment_id} закрыт.",
                main_menu(),
            )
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
            SELECT DISTINCT chat_id
            FROM subscriptions
            WHERE tenant_id = ?
            """,
            (item.tenant_id,),
        ).fetchall()

    if not rows:
        return {
            "ok": True,
            "sent": 0,
            "failed": 0,
        }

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

    return {
        "ok": True,
        "sent": sent,
        "failed": failed,
    }


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "3000"))
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=port,
    )
