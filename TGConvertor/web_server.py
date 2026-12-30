"""Local HTTP server combining the TGConvertor web workspace with phone-number login."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import mimetypes
import os
import re
import urllib.parse
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import __version__
from .api import API, APIData
from .exceptions import MissingDependencyError, ValidationError
from .login import login_account, parse_accounts, session_name

LOCAL_ENV_KEYS = (
    "TGCONVERTOR_API_ID",
    "TGCONVERTOR_API_HASH",
    "TGCONVERTOR_2FA_PASSWORD",
)
API_PRESETS: dict[str, APIData] = {
    "desktop": API.TelegramDesktop,
    "android": API.TelegramAndroid,
    "ios": API.TelegramIOS,
    "macos": API.TelegramMacOS,
}
MAX_JSON_BODY = 512 * 1024
_SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.session$")
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_MIME_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".ico": "image/x-icon",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".txt": "text/plain; charset=utf-8",
    ".wasm": "application/wasm",
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".whl": "application/octet-stream",
    ".zip": "application/zip",
}


@dataclass(frozen=True)
class LoginTarget:
    index: int
    phone: str
    url: str
    path: Path
    password: str | None


@dataclass(frozen=True)
class LoginBatch:
    targets: list[LoginTarget]
    api: APIData
    api_source: str
    output_dir: Path
    batch_password: str | None
    timeout: float
    interval: float


def read_local_env(env_file: Path = Path(".env")) -> dict[str, str]:
    """Read supported TGCONVERTOR_* settings from a local .env file."""
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    values: dict[str, str] = {}
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        name = name.strip().removeprefix("export ").strip()
        if name in LOCAL_ENV_KEYS:
            value = value.strip().strip("'\"")
            if value:
                values[name] = value
    return values


def get_api_preset(name: str) -> APIData:
    key = (name or "desktop").strip().lower()
    if key not in API_PRESETS:
        raise ValidationError(f"Unsupported API preset: {name}")
    return API_PRESETS[key]


def resolve_api(
    *,
    api_id: str | int | None = None,
    api_hash: str | None = None,
    api_preset: str = "desktop",
    env_file: Path = Path(".env"),
) -> tuple[APIData, str, bool]:
    """Resolve API credentials with precedence: explicit override > env > .env > preset."""
    local = read_local_env(env_file)
    has_default_password = bool(
        os.getenv("TGCONVERTOR_2FA_PASSWORD") or local.get("TGCONVERTOR_2FA_PASSWORD")
    )

    override_id = "" if api_id is None else str(api_id).strip()
    override_hash = "" if api_hash is None else str(api_hash).strip()
    if override_id or override_hash:
        if not override_id or not override_hash:
            raise ValidationError("Provide both API ID and API hash, or leave both empty")
        try:
            return (
                APIData(api_id=int(override_id), api_hash=override_hash),
                "override",
                has_default_password,
            )
        except ValueError:
            raise ValidationError("Invalid API ID or API hash") from None

    env_id = os.getenv("TGCONVERTOR_API_ID")
    env_hash = os.getenv("TGCONVERTOR_API_HASH")
    local_id = local.get("TGCONVERTOR_API_ID")
    local_hash = local.get("TGCONVERTOR_API_HASH")
    final_id = env_id or local_id
    final_hash = env_hash or local_hash
    if final_id is None and final_hash is None:
        return get_api_preset(api_preset), "preset", has_default_password
    if not final_id or not final_hash:
        raise ValidationError(
            "Set both TGCONVERTOR_API_ID and TGCONVERTOR_API_HASH (environment or .env)"
        )
    source = "env" if (env_id or env_hash) else "dotenv"
    try:
        return APIData(api_id=int(final_id), api_hash=final_hash), source, has_default_password
    except ValueError:
        raise ValidationError("Invalid TGCONVERTOR_API_ID or TGCONVERTOR_API_HASH") from None


def resolve_static_dir(explicit: Path | None = None) -> Path:
    """Locate the built web/dist directory."""
    candidates = (
        [explicit]
        if explicit is not None
        else [
            Path.cwd() / "web" / "dist",
            Path(__file__).resolve().parent.parent / "web" / "dist",
        ]
    )
    for candidate in candidates:
        resolved = candidate.resolve()
        if (resolved / "index.html").is_file():
            return resolved
    checked = ", ".join(str(c) for c in candidates)
    raise FileNotFoundError(
        f"Built web assets not found ({checked}). Build them first with:\n"
        "  npm ci --prefix web && npm run prepare:runtime --prefix web && npm run build --prefix web"
    )


def safe_session_filename(name: str) -> str:
    """Validate a flat .session filename without path traversal."""
    if not isinstance(name, str) or not _SESSION_NAME_RE.fullmatch(name):
        raise ValidationError("Invalid session file name")
    return name


def resolve_session_file(output_dir: Path, name: str) -> Path:
    """Return a validated existing .session file inside output_dir."""
    clean = safe_session_filename(name)
    root = output_dir.resolve()
    candidate = output_dir / clean
    if candidate.is_symlink() or not candidate.is_file():
        raise FileNotFoundError(f"Session file not found: {clean}")
    resolved = candidate.resolve()
    if resolved.parent != root:
        raise ValidationError("Invalid session file path")
    return resolved


def list_session_files(output_dir: Path) -> list[dict[str, object]]:
    """List saved .session files in output_dir sorted newest first."""
    if not output_dir.is_dir():
        return []
    entries: list[tuple[float, str, int]] = []
    for item in output_dir.iterdir():
        if item.is_symlink() or not item.is_file():
            continue
        if not _SESSION_NAME_RE.fullmatch(item.name):
            continue
        try:
            stat = item.stat()
        except OSError:
            continue
        entries.append((stat.st_mtime, item.name, stat.st_size))
    entries.sort(key=lambda row: (-row[0], row[1]))
    return [
        {
            "name": name,
            "size": size,
            "modifiedAt": datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(),
        }
        for mtime, name, size in entries
    ]


def build_sessions_zip(output_dir: Path, names: list[str] | None = None) -> bytes:
    """Bundle requested (or all) .session files from output_dir into an in-memory ZIP."""
    if names:
        seen: set[str] = set()
        files: list[Path] = []
        for raw_name in names:
            clean = safe_session_filename(raw_name)
            if clean in seen:
                continue
            seen.add(clean)
            files.append(resolve_session_file(output_dir, clean))
    else:
        listed = list_session_files(output_dir)
        files = [resolve_session_file(output_dir, str(item["name"])) for item in listed]
    if not files:
        raise ValidationError("No .session files available to download")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            archive.writestr(path.name, path.read_bytes())
    return buffer.getvalue()


def _parse_float(
    value: object, *, default: float, minimum: float, maximum: float, name: str
) -> float:
    if value is None or value == "":
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        raise ValidationError(f"Invalid {name}") from None
    if not minimum <= parsed <= maximum:
        raise ValidationError(f"{name} must be between {minimum:g} and {maximum:g}")
    return parsed


def prepare_login_batch(
    payload: dict[str, object],
    *,
    output_dir: Path,
    env_file: Path = Path(".env"),
) -> LoginBatch:
    """Validate a web login request before starting any network operations."""
    if not isinstance(payload, dict):
        raise ValidationError("Request payload must be a JSON object")
    accounts_text = payload.get("accountsText")
    if not isinstance(accounts_text, str) or not accounts_text.strip():
        raise ValidationError("Enter at least one phone number and code URL")
    entries = parse_accounts(accounts_text)
    api, api_source, _ = resolve_api(
        api_id=payload.get("apiId"),  # type: ignore[arg-type]
        api_hash=payload.get("apiHash"),  # type: ignore[arg-type]
        api_preset=str(payload.get("apiPreset") or "desktop"),
        env_file=env_file,
    )
    timeout = _parse_float(
        payload.get("timeout"), default=180.0, minimum=1.0, maximum=600.0, name="timeout"
    )
    interval = _parse_float(
        payload.get("interval"), default=3.0, minimum=0.2, maximum=30.0, name="interval"
    )
    raw_password = payload.get("password")
    if raw_password is not None and not isinstance(raw_password, str):
        raise ValidationError("Invalid 2FA password")
    local = read_local_env(env_file)
    batch_password = (
        (raw_password.strip() if raw_password else "")
        or os.getenv("TGCONVERTOR_2FA_PASSWORD")
        or local.get("TGCONVERTOR_2FA_PASSWORD")
        or None
    )

    targets: list[LoginTarget] = []
    seen_names: set[str] = set()
    for index, (phone, url, account_password) in enumerate(entries):
        filename = session_name(phone)
        if filename in seen_names:
            raise ValidationError(f"Duplicate phone number in accounts list: {phone}")
        seen_names.add(filename)
        targets.append(
            LoginTarget(
                index=index,
                phone=phone,
                url=url,
                path=output_dir / filename,
                password=account_password,
            )
        )
    return LoginBatch(
        targets=targets,
        api=api,
        api_source=api_source,
        output_dir=output_dir,
        batch_password=batch_password,
        timeout=timeout,
        interval=interval,
    )


async def execute_login_batch(
    batch: LoginBatch,
    *,
    emit: Callable[[dict[str, object]], None],
    is_cancelled: Callable[[], bool] | None = None,
) -> dict[str, object]:
    """Run batch login sequentially, emitting structured progress events."""
    batch.output_dir.mkdir(parents=True, exist_ok=True)
    cancelled_check = is_cancelled or (lambda: False)
    emit(
        {
            "type": "start",
            "total": len(batch.targets),
            "apiId": batch.api.api_id,
            "apiSource": batch.api_source,
            "outputDir": str(batch.output_dir),
            "items": [
                {"index": item.index, "phone": item.phone, "filename": item.path.name}
                for item in batch.targets
            ],
        }
    )

    succeeded = 0
    failed = 0
    skipped = 0
    cancelled = False
    saved_files: list[str] = []
    existing_files: list[str] = []
    fatal_error: str | None = None

    for item in batch.targets:
        if cancelled_check():
            cancelled = True
            emit({"type": "cancelled", "index": item.index, "phone": item.phone})
            break
        if item.path.exists() or item.path.is_symlink():
            skipped += 1
            size = item.path.stat().st_size if item.path.is_file() else 0
            if item.path.is_file() and not item.path.is_symlink():
                existing_files.append(item.path.name)
            emit(
                {
                    "type": "item",
                    "index": item.index,
                    "phone": item.phone,
                    "filename": item.path.name,
                    "status": "exists",
                    "size": size,
                    "message": f"Output already exists: {item.path.name}",
                }
            )
            continue

        def on_status(stage: str, message: str, *, _item: LoginTarget = item) -> None:
            emit(
                {
                    "type": "progress",
                    "index": _item.index,
                    "phone": _item.phone,
                    "filename": _item.path.name,
                    "stage": stage,
                    "message": message,
                }
            )

        try:
            saved = await login_account(
                item.phone,
                item.url,
                api=batch.api,
                output=item.path,
                password=item.password or batch.batch_password,
                prompt_password=None,
                on_status=on_status,
                timeout=batch.timeout,
                interval=batch.interval,
            )
        except MissingDependencyError as exc:
            failed += 1
            fatal_error = str(exc)
            emit(
                {
                    "type": "item",
                    "index": item.index,
                    "phone": item.phone,
                    "filename": item.path.name,
                    "status": "failed",
                    "error": fatal_error,
                }
            )
            break
        except Exception as exc:
            failed += 1
            emit(
                {
                    "type": "item",
                    "index": item.index,
                    "phone": item.phone,
                    "filename": item.path.name,
                    "status": "failed",
                    "error": str(exc),
                }
            )
        else:
            succeeded += 1
            saved_files.append(saved.name)
            emit(
                {
                    "type": "item",
                    "index": item.index,
                    "phone": item.phone,
                    "filename": saved.name,
                    "status": "saved",
                    "size": saved.stat().st_size,
                    "savedPath": str(saved),
                }
            )

    summary: dict[str, object] = {
        "type": "summary",
        "total": len(batch.targets),
        "succeeded": succeeded,
        "failed": failed,
        "skipped": skipped,
        "cancelled": cancelled,
        "files": saved_files,
        "existingFiles": existing_files,
    }
    if fatal_error:
        summary["error"] = fatal_error
    emit(summary)
    return summary


def build_status_payload(*, output_dir: Path, env_file: Path = Path(".env")) -> dict[str, object]:
    """Build non-secret local server status metadata for the web UI."""
    api_error: str | None = None
    api_info: dict[str, object]
    try:
        api, source, has_default_password = resolve_api(env_file=env_file)
        api_info = {
            "source": source,
            "apiId": api.api_id,
            "hasApiHash": True,
            "hasDefaultPassword": has_default_password,
        }
    except ValidationError as exc:
        api_error = str(exc)
        local = read_local_env(env_file)
        api_info = {
            "source": "error",
            "apiId": None,
            "hasApiHash": False,
            "hasDefaultPassword": bool(
                os.getenv("TGCONVERTOR_2FA_PASSWORD") or local.get("TGCONVERTOR_2FA_PASSWORD")
            ),
        }
    return {
        "ok": True,
        "mode": "local-server",
        "version": __version__,
        "outputDir": str(output_dir),
        "telethonInstalled": importlib.util.find_spec("telethon") is not None,
        "configuredApi": api_info,
        "apiConfigError": api_error,
    }


_TAURI_ORIGINS = frozenset(
    {"tauri://localhost", "http://tauri.localhost", "https://tauri.localhost"}
)


def is_tauri_origin(origin: str | None) -> bool:
    """The packaged desktop shell serves its page from a custom Tauri origin."""
    return bool(origin) and origin.strip().lower().rstrip("/") in _TAURI_ORIGINS


def is_allowed_origin(origin: str | None, host_header: str | None) -> bool:
    """Allow same-origin, loopback dev servers and the packaged Tauri shell."""
    if not origin:
        return True
    if is_tauri_origin(origin):
        return True
    parsed = urllib.parse.urlsplit(origin)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    origin_host = parsed.netloc.lower()
    request_host = (host_header or "").strip().lower()
    if request_host and origin_host == request_host:
        return True
    request_hostname = (
        urllib.parse.urlsplit(f"http://{request_host}").hostname if request_host else None
    )
    return parsed.hostname.lower() in _LOOPBACK_HOSTS and (
        request_hostname is None or request_hostname.lower() in _LOOPBACK_HOSTS
    )


def guess_content_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _MIME_TYPES:
        return _MIME_TYPES[ext]
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


class TGConvertorWebServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        static_dir: Path,
        output_dir: Path,
        env_file: Path = Path(".env"),
    ):
        self.static_dir = static_dir.resolve()
        self.output_dir = output_dir
        self.env_file = env_file
        super().__init__(server_address, WebRequestHandler)


class WebRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: TGConvertorWebServer

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        *,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self._cors_headers()
        self.end_headers()
        if not head_only and body:
            self.wfile.write(body)
        self.close_connection = True

    def _cors_headers(self) -> None:
        """Allow the packaged Tauri shell (different origin) to read responses."""
        origin = (self.headers.get("Origin") or "").strip()
        if is_tauri_origin(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def do_OPTIONS(self) -> None:  # noqa: N802
        if not self._check_origin():
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        self._cors_headers()
        if is_tauri_origin(self.headers.get("Origin")):
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers", self.headers.get("Access-Control-Request-Headers") or "Content-Type"
            )
            self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def _send_json(self, status: int, data: object) -> None:
        body = (json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8")
        self._send_bytes(
            status,
            body,
            content_type="application/json; charset=utf-8",
            extra_headers={"Cache-Control": "no-store"},
        )

    def _read_json_body(self) -> dict[str, object]:
        raw_length = self.headers.get("Content-Length")
        if not raw_length:
            return {}
        try:
            length = int(raw_length)
        except ValueError:
            raise ValidationError("Invalid Content-Length") from None
        if length < 0 or length > MAX_JSON_BODY:
            raise OverflowError("Request payload is too large")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ValidationError("Invalid JSON request body") from None
        if not isinstance(data, dict):
            raise ValidationError("Request body must be a JSON object")
        return data

    def _check_origin(self) -> bool:
        origin = self.headers.get("Origin")
        sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch_site == "cross-site" and not is_tauri_origin(origin):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Cross-site requests are not allowed"})
            return False
        if not is_allowed_origin(origin, self.headers.get("Host")):
            self._send_json(
                HTTPStatus.FORBIDDEN, {"error": "Cross-origin requests are not allowed"}
            )
            return False
        return True

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle_get(head_only=True)

    def do_GET(self) -> None:  # noqa: N802
        self._handle_get(head_only=False)

    def _handle_get(self, *, head_only: bool) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        route = parsed.path

        if route.startswith("/api/") and not self._check_origin():
            return

        if route == "/api/status":
            payload = build_status_payload(
                output_dir=self.server.output_dir, env_file=self.server.env_file
            )
            body = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            self._send_bytes(
                HTTPStatus.OK,
                body,
                content_type="application/json; charset=utf-8",
                extra_headers={"Cache-Control": "no-store"},
                head_only=head_only,
            )
            return

        if route == "/api/sessions":
            payload = {
                "outputDir": str(self.server.output_dir),
                "files": list_session_files(self.server.output_dir),
            }
            body = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            self._send_bytes(
                HTTPStatus.OK,
                body,
                content_type="application/json; charset=utf-8",
                extra_headers={"Cache-Control": "no-store"},
                head_only=head_only,
            )
            return

        if route.startswith("/api/sessions/"):
            raw_name = urllib.parse.unquote(route.removeprefix("/api/sessions/"))
            try:
                path = resolve_session_file(self.server.output_dir, raw_name)
                data = path.read_bytes()
            except ValidationError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            except FileNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                return
            self._send_bytes(
                HTTPStatus.OK,
                data,
                content_type="application/octet-stream",
                extra_headers={
                    "Cache-Control": "no-store",
                    "Content-Disposition": f'attachment; filename="{path.name}"',
                },
                head_only=head_only,
            )
            return

        if route.startswith("/api/"):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "API endpoint not found"})
            return

        self._serve_static(route, head_only=head_only)

    def _serve_static(self, route: str, *, head_only: bool) -> None:
        relative = urllib.parse.unquote(route.lstrip("/"))
        if not relative or relative.endswith("/"):
            relative = relative + "index.html"
        root = self.server.static_dir
        candidate = (root / relative).resolve()
        if candidate != root and root not in candidate.parents:
            self._send_bytes(
                HTTPStatus.FORBIDDEN, b"Forbidden", content_type="text/plain; charset=utf-8"
            )
            return
        if not candidate.is_file():
            self._send_bytes(
                HTTPStatus.NOT_FOUND, b"Not Found", content_type="text/plain; charset=utf-8"
            )
            return
        cache_control = (
            "no-cache"
            if candidate.name in ("index.html", "sw.js", "manifest.json")
            else "public, max-age=3600"
        )
        self._send_bytes(
            HTTPStatus.OK,
            candidate.read_bytes(),
            content_type=guess_content_type(candidate),
            extra_headers={"Cache-Control": cache_control},
            head_only=head_only,
        )

    def do_POST(self) -> None:  # noqa: N802
        if not self._check_origin():
            return
        parsed = urllib.parse.urlsplit(self.path)
        route = parsed.path

        if route == "/api/sessions/zip":
            try:
                body = self._read_json_body()
                raw_files = body.get("files")
                if raw_files is not None and (
                    not isinstance(raw_files, list)
                    or not all(isinstance(item, str) for item in raw_files)
                ):
                    raise ValidationError("files must be an array of session filenames")
                archive = build_sessions_zip(self.server.output_dir, raw_files)
            except OverflowError as exc:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": str(exc)})
                return
            except ValidationError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            except FileNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                return
            self._send_bytes(
                HTTPStatus.OK,
                archive,
                content_type="application/zip",
                extra_headers={
                    "Cache-Control": "no-store",
                    "Content-Disposition": 'attachment; filename="tg-sessions.zip"',
                },
            )
            return

        if route == "/api/login":
            try:
                body = self._read_json_body()
                batch = prepare_login_batch(
                    body, output_dir=self.server.output_dir, env_file=self.server.env_file
                )
            except OverflowError as exc:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": str(exc)})
                return
            except ValidationError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._stream_login(batch)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "API endpoint not found"})

    def _stream_login(self, batch: LoginBatch) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        disconnected = False

        def emit(event: dict[str, object]) -> None:
            nonlocal disconnected
            if disconnected:
                return
            chunk = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
            try:
                self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii"))
                self.wfile.write(chunk)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
            except OSError:
                disconnected = True

        asyncio.run(execute_login_batch(batch, emit=emit, is_cancelled=lambda: disconnected))
        if not disconnected:
            try:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except OSError:
                pass


def create_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    static_dir: Path | None = None,
    output_dir: Path = Path("sessions"),
    env_file: Path = Path(".env"),
) -> TGConvertorWebServer:
    """Create a configured local TGConvertor web server."""
    resolved_static = resolve_static_dir(static_dir)
    return TGConvertorWebServer(
        (host, port), static_dir=resolved_static, output_dir=output_dir, env_file=env_file
    )
