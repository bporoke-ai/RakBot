"""HTTP-интерфейс панели Telegram Mini App."""

import hmac
import json
import os
import re
import time
from functools import partial
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit


_STATIC = Path(__file__).with_name("miniapp")
_INIT_HEADER = "X-Telegram-Init-Data"
_CSP = (
    "default-src 'none'; script-src 'self' https://telegram.org/js/telegram-web-app.js; "
    "style-src 'self' 'unsafe-inline'; font-src 'self'; img-src 'self' data:; connect-src 'self'; "
    "frame-ancestors 'self' https://web.telegram.org https://*.web.telegram.org; "
    "base-uri 'none'; form-action 'none'"
)


class PanelError(Exception):
    """Сообщение, которое можно показать пользователю панели."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


def _invalid_constant(value):
    raise ValueError


def _check_owner(request, secret, owner_id):
    headers = request.headers.getall(_INIT_HEADER, [])
    try:
        if len(headers) != 1:
            raise ValueError
        pairs = parse_qsl(headers[0], keep_blank_values=True, strict_parsing=True,
                          errors="strict", max_num_fields=64)
        fields = _unique_fields(pairs)
        if any(
            not re.fullmatch(r"[a-zA-Z0-9_]+", key) or "\n" in value or "\r" in value
            for key, value in pairs
        ):
            raise ValueError
        supplied = fields.pop("hash")
        check = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
        expected = hmac.digest(secret, check.encode(), "sha256").hex()
        if not hmac.compare_digest(expected, supplied):
            raise ValueError
        if not fields["auth_date"].isascii() or not fields["auth_date"].isdigit():
            raise ValueError
        age = int(time.time()) - int(fields["auth_date"])
        if not -30 <= age <= 3600:
            raise ValueError
        user_id = json.loads(fields["user"], object_pairs_hook=_unique_fields)["id"]
        if type(user_id) is not int:
            raise ValueError
    except (ValueError, KeyError, TypeError, RecursionError):
        raise PanelError("Откройте панель заново в Telegram.", 401) from None
    if user_id != owner_id:
        raise PanelError("Доступ запрещён.", 403)


async def _static_file(request, *, name):
    from aiohttp import web

    path = _STATIC / name
    if not path.is_file():
        raise web.HTTPNotFound()
    return web.FileResponse(path)


def make_app(token, owner_id, get_state, act, prefix="/"):
    from aiohttp import web

    secret = hmac.digest(b"WebAppData", token.encode(), "sha256")
    api = prefix + "api/"

    @web.middleware
    async def protect(request, handler):
        is_api = request.path.startswith(api)
        try:
            if is_api:
                _check_owner(request, secret, owner_id)
            response = await handler(request)
        except PanelError as exc:
            response = web.json_response({"error": str(exc)}, status=exc.status)
        except web.HTTPException as exc:
            if not is_api:
                raise
            message = "Слишком большой запрос." if exc.status == 413 else "Недопустимый запрос."
            response = web.json_response({"error": message}, status=exc.status)
        except Exception:
            response = web.json_response({"error": "Ошибка сервера."}, status=500)
        if is_api:
            response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = _CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    async def state(request):
        return web.json_response(get_state())

    async def action(request):
        if request.content_type != "application/json" or "Content-Encoding" in request.headers:
            raise PanelError("Ожидается запрос application/json без сжатия.", 415)
        try:
            payload = json.loads(
                (await request.read()).decode("utf-8"),
                object_pairs_hook=_unique_fields,
                parse_constant=_invalid_constant,
            )
        except (ValueError, RecursionError):
            raise PanelError("Неверный формат JSON.") from None
        if not isinstance(payload, dict):
            raise PanelError("Ожидается объект JSON.")
        return web.json_response(await act(payload))

    app = web.Application(middlewares=[protect], client_max_size=16 * 1024)
    app.router.add_get(api + "state", state, allow_head=False)
    app.router.add_post(api + "action", action)
    for name in ("", "index.html", "app.css", "app.js", "night.webp", "Manrope-OFL.txt",
                 "manrope-cyrillic-wght-normal.woff2", "manrope-latin-wght-normal.woff2"):
        app.router.add_get(prefix + name, partial(_static_file, name=name or "index.html"))
    return app


def panel_url():
    """Публичный HTTPS-адрес. Один и тот же префикс у кнопки, статики и API."""
    raw = os.getenv("BOT_WEBAPP_URL", "").strip()
    if not raw:
        return None
    url = urlsplit(raw)
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or "?" in raw or "#" in raw or not re.fullmatch(r"[a-zA-Z0-9.-]+(:[0-9]+)?", url.netloc)
            or not re.fullmatch(r"(/[a-zA-Z0-9_-]+)*/?", url.path) or url.port == 0):
        raise ValueError("BOT_WEBAPP_URL должен быть HTTPS-адресом без параметров")
    return raw.rstrip("/") + "/"


async def serve(url, token, owner_id, get_state, act):
    from aiohttp import web

    host = os.getenv("BOT_WEBAPP_HOST", "127.0.0.1")
    port = int(os.getenv("BOT_WEBAPP_PORT") or os.getenv("PORT") or "8080")
    if not 1 <= port <= 65535:
        raise ValueError("Некорректный BOT_WEBAPP_PORT")
    runner = web.AppRunner(make_app(token, owner_id, get_state, act, urlsplit(url).path),
                           access_log=None, auto_decompress=False)
    await runner.setup()
    try:
        await web.TCPSite(runner, host, port).start()
    except BaseException:
        await runner.cleanup()
        raise
    return runner
