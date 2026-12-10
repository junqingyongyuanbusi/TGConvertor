"""Phone-number login that writes new Telethon .session files."""

import asyncio
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path

from .api import APIData
from .exceptions import MissingDependencyError, ValidationError
from .manager import SessionManager

ACCOUNT_SEPARATOR = "----"
DEFAULT_CODE_LENGTH = 5
CODE_ATTEMPTS = 3
MAX_RESPONSE = 64 * 1024


@dataclass(frozen=True)
class CodeResult:
    code: str
    password: str | None = None


_SERVICE_BLOCKED = {
    "frozen": "Code service reports the account is frozen",
    "banned": "Code service reports the account is banned",
    "invalid": "Code service reports the account session is invalid",
}
_SERVICE_RESTART = {
    "idle",
    "timeout",
    "stale",
    "busy",
    "limited",
    "setup_failed",
    "route_changed",
    "route_expired",
    "guard_unavailable",
}


class _TransientError(Exception):
    """The code service is briefly unavailable; retry within the deadline."""


def parse_accounts(text: str) -> list[tuple[str, str, str | None]]:
    """Parse 'phone----code-url' or 'phone | 2fa-password | code-url' lines."""
    accounts = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        password = None
        if "|" in line:
            fields = [field.strip() for field in line.split("|", 2)]
            if len(fields) == 2 and fields[1].startswith(("http://", "https://")):
                phone, url = fields
            elif len(fields) == 3:
                phone, password, url = fields
                password = password or None
            else:
                raise ValidationError(
                    f"Line {number}: expected phone | [2fa-password |] https://code-api"
                )
        else:
            phone, _, url = line.partition(ACCOUNT_SEPARATOR)
            url = url.strip()
        phone = re.sub(r"[\s().-]", "", phone)
        if not re.fullmatch(r"\+?\d{5,15}", phone) or not url.startswith(("http://", "https://")):
            raise ValidationError(
                f"Line {number}: expected phone----https://... or phone | [2fa |] https://..."
            )
        accounts.append((phone, url, password))
    if not accounts:
        raise ValidationError("No account entries found")
    return accounts


def session_name(phone: str) -> str:
    digits = re.sub(r"\D", "", phone)
    if not digits:
        raise ValidationError("Phone number must contain digits")
    return f"{digits}.session"


def extract_codes(text: str, length: int = DEFAULT_CODE_LENGTH) -> list[str]:
    """Telegram codes of the expected length, ignoring longer numbers."""
    return re.findall(rf"(?<!\d)\d{{{length}}}(?!\d)", text)


def _fetch_text(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "tgconvertor"})
    with urllib.request.urlopen(request, timeout=15) as response:
        return response.read(MAX_RESPONSE).decode("utf-8", "replace")


def _post_json(url: str, payload: dict) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "tgconvertor"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = response.read(MAX_RESPONSE)
    except urllib.error.HTTPError as exc:
        try:
            result = json.loads(exc.read(MAX_RESPONSE))
        except ValueError:
            result = {}
        detail = result if isinstance(result, dict) else {}
        if exc.code in (429, 502, 503, 504):
            raise _TransientError(detail.get("message") or f"HTTP {exc.code}") from None
        raise ValidationError(
            detail.get("message") or f"Code API returned HTTP {exc.code}"
        ) from None
    try:
        result = json.loads(body)
    except ValueError:
        raise ValidationError("Code API returned an unexpected response") from None
    if not isinstance(result, dict):
        raise ValidationError("Code API returned an unexpected response")
    if result.get("ok") is False:
        message = result.get("message") or "Code API rejected the request"
        if result.get("error") == "service_updating":
            raise _TransientError(message)
        raise ValidationError(message)
    return result


async def _fetch_service_code(
    url: str, *, seen: Collection[str], timeout: float, interval: float
) -> str:
    """Poll a token-in-fragment code service through its JSON start/status API."""
    parts = urllib.parse.urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    token = parts.fragment
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    restart = True
    while True:
        try:
            if restart:
                data = await asyncio.to_thread(
                    _post_json, f"{origin}/api/start", {"token": token, "new_only": False}
                )
            else:
                data = await asyncio.to_thread(_post_json, f"{origin}/api/status", {"token": token})
        except (OSError, _TransientError):
            pass  # The service is briefly unavailable; retry until the deadline.
        else:
            code = data.get("code")
            if code and str(code) not in seen:
                return CodeResult(str(code))
            state = data.get("state")
            message = _SERVICE_BLOCKED.get(state)
            if message:
                raise ValidationError(message) from None
            restart = state in _SERVICE_RESTART
        if loop.time() >= deadline:
            raise ValidationError(f"No unused code arrived within {timeout:g} seconds")
        await asyncio.sleep(interval)


def _get_json(url: str) -> dict:
    request = urllib.request.Request(
        url, headers={"User-Agent": "tgconvertor", "Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        body = response.read(MAX_RESPONSE)
    try:
        result = json.loads(body)
    except ValueError:
        raise ValidationError("Code API returned an unexpected response") from None
    if not isinstance(result, dict):
        raise ValidationError("Code API returned an unexpected response")
    return result


def _query_api_url(url: str) -> str | None:
    parts = urllib.parse.urlsplit(url)
    params = urllib.parse.parse_qs(parts.query)
    if "type" not in params or "apikey" not in params:
        return None
    query = urllib.parse.urlencode({"type": params["type"][0], "apikey": params["apikey"][0]})
    return f"{parts.scheme}://{parts.netloc}/api/code?{query}"


async def _fetch_query_service_code(
    url: str, *, length: int, timeout: float, interval: float
) -> CodeResult:
    """Poll a 'type/apikey' JSON code API until it returns a login code."""
    api_url = _query_api_url(url)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        try:
            data = await asyncio.to_thread(_get_json, api_url)
        except (OSError, _TransientError):
            pass  # The service is briefly unavailable; retry until the deadline.
        else:
            status = data.get("status")
            if status in (1, "1"):
                text = re.sub(r"<[^>]+>", " ", str(data.get("msg") or ""))
                codes = extract_codes(text, length)
                code = codes[0] if codes else text.strip()
                if code:
                    password = str(data.get("2fa") or "").strip() or None
                    return CodeResult(code, password)
            elif status in (-1, "-1"):
                try:
                    wait = float(data.get("msg"))
                except (TypeError, ValueError):
                    wait = 5.0
                await asyncio.sleep(max(1.0, wait + 1.0))
                continue
        if loop.time() >= deadline:
            raise ValidationError(f"No code arrived within {timeout:g} seconds")
        await asyncio.sleep(interval)


async def fetch_code(
    url: str,
    *,
    length: int = DEFAULT_CODE_LENGTH,
    seen: Collection[str] = (),
    timeout: float = 180.0,
    interval: float = 3.0,
) -> CodeResult:
    """Obtain an unused login code from the configured code service."""
    if urllib.parse.urlsplit(url).fragment:
        return await _fetch_service_code(url, seen=seen, timeout=timeout, interval=interval)
    if _query_api_url(url):
        return await _fetch_query_service_code(
            url, length=length, timeout=timeout, interval=interval
        )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        try:
            text = await asyncio.to_thread(_fetch_text, url)
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500 and exc.code != 429:
                raise ValidationError(
                    f"Code API rejected the request with HTTP {exc.code}"
                ) from None
        except OSError:
            pass  # Transient connection failure; retry until the deadline.
        else:
            for code in extract_codes(text, length):
                if code not in seen:
                    return CodeResult(code)
        if loop.time() >= deadline:
            raise ValidationError(
                f"No unused {length}-digit code arrived within {timeout:g} seconds"
            )
        await asyncio.sleep(interval)


def _telethon():
    try:
        import telethon
        import telethon.errors
        import telethon.sessions
    except ImportError:
        raise MissingDependencyError(
            'Install the login client with: pip install "tgconvertor[telethon]"'
        ) from None
    return telethon


async def login_account(
    phone: str,
    code_url: str,
    *,
    api: APIData,
    output: str | Path,
    password: str | None = None,
    prompt_password: Callable[[], str] | None = None,
    on_status: Callable[[str, str], None] | None = None,
    timeout: float = 180.0,
    interval: float = 3.0,
) -> Path:
    """Log in one number and save its authorization as a new Telethon .session file."""

    def emit(stage: str, message: str) -> None:
        if on_status is not None:
            on_status(stage, message)

    path = Path(output)
    if path.exists() or path.is_symlink():
        raise FileExistsError(f"Output already exists: {path}")
    telethon = _telethon()
    client = telethon.TelegramClient(
        telethon.sessions.StringSession(),
        api.api_id,
        api.api_hash,
        device_model=api.device_model,
        system_version=api.system_version,
        app_version=api.app_version,
        lang_code=api.lang_code,
        system_lang_code=api.system_lang_code,
        receive_updates=False,
    )
    try:
        emit("connecting", "Connecting to Telegram")
        await client.connect()
        emit("sending_code", "Requesting login code")
        sent = await client.send_code_request(phone)
        length = getattr(sent.type, "length", None) or DEFAULT_CODE_LENGTH
        seen: set[str] = set()
        for attempt in range(CODE_ATTEMPTS):
            emit("waiting_code", f"Waiting for login code ({attempt + 1}/{CODE_ATTEMPTS})")
            login_code = await fetch_code(
                code_url, length=length, seen=seen, timeout=timeout, interval=interval
            )
            emit("signing_in", "Submitting login code")
            try:
                await client.sign_in(
                    phone=phone, code=login_code.code, phone_code_hash=sent.phone_code_hash
                )
            except (
                telethon.errors.PhoneCodeInvalidError,
                telethon.errors.PhoneCodeExpiredError,
            ):
                seen.add(login_code.code)
                if attempt + 1 == CODE_ATTEMPTS:
                    raise ValidationError("Telegram rejected every retrieved login code") from None
                emit("code_retry", "Code rejected or expired, retrying")
                continue
            except telethon.errors.SessionPasswordNeededError:
                supplied = (
                    password
                    or login_code.password
                    or (prompt_password() if prompt_password else None)
                )
                if not supplied:
                    raise ValidationError(
                        "Two-step verification is enabled; pass --password or set "
                        "TGCONVERTOR_2FA_PASSWORD"
                    ) from None
                emit("verifying_2fa", "Verifying two-step verification password")
                try:
                    await client.sign_in(password=supplied)
                except telethon.errors.PasswordHashInvalidError:
                    raise ValidationError("Two-step verification password was rejected") from None
            break
        emit("saving", "Saving .session file")
        session = SessionManager.from_telethon_string(client.session.save(), api=api)
        await session.to_telethon_file(path)
    finally:
        await client.disconnect()
    return path
