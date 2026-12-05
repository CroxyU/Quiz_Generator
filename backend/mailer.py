"""Отправка писем (сброс пароля, напоминания). Настраивается переменными окружения SMTP_*.

Если SMTP не настроен, письмо выводится в консоль сервера — этого достаточно для разработки.
В продакшене обязательно настройте SMTP, иначе пользователи не получат ссылки.
"""
import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid


def is_configured() -> bool:
    return bool(os.getenv("SMTP_HOST"))


def app_base_url() -> str:
    return os.getenv("APP_BASE_URL", "http://localhost:8000").rstrip("/")


def send_email(to: str, subject: str, text: str) -> bool:
    """Синхронная отправка (вызывать через run_in_threadpool). Возвращает True, если письмо ушло."""
    if not is_configured():
        print(f"\n[mail] SMTP не настроен. Письмо для {to}\n  Тема: {subject}\n{text}\n")
        return False

    host = os.environ["SMTP_HOST"]
    security = os.getenv("SMTP_SECURITY", "starttls").lower()          # starttls | ssl | none
    port = int(os.getenv("SMTP_PORT", "465" if security == "ssl" else "587"))
    sender = os.getenv("SMTP_FROM") or os.getenv("SMTP_USER") or "noreply@localhost"

    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = sender, to, subject
    message["Date"], message["Message-ID"] = formatdate(localtime=False), make_msgid()
    message.set_content(text)

    try:
        context = ssl.create_default_context()
        if security == "ssl":
            server = smtplib.SMTP_SSL(host, port, timeout=20, context=context)
        else:
            server = smtplib.SMTP(host, port, timeout=20)
        with server:
            if security == "starttls":
                server.starttls(context=context)
            if os.getenv("SMTP_USER"):
                server.login(os.environ["SMTP_USER"], os.getenv("SMTP_PASSWORD", ""))
            server.send_message(message)
        return True
    except Exception as exc:  # noqa: BLE001 — ошибку почты не показываем пользователю
        print(f"[mail] Не удалось отправить письмо для {to}: {exc!r}")
        return False
