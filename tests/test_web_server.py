import io
import json
import socket
import threading
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from typer.testing import CliRunner

from TGConvertor import MissingDependencyError, SessionManager, ValidationError, web_server
from TGConvertor import login as login_module
from TGConvertor.__main__ import app
from TGConvertor.login import CodeResult, login_account
from TGConvertor.web_server import (
    WebRequestHandler,
    build_sessions_zip,
    build_status_payload,
    execute_login_batch,
    is_allowed_origin,
    list_session_files,
    prepare_login_batch,
    resolve_api,
    resolve_session_file,
    resolve_static_dir,
    safe_session_filename,
)

runner = CliRunner()


@pytest.fixture(autouse=True)
def clean_web_env(monkeypatch):
    for name in ("TGCONVERTOR_API_ID", "TGCONVERTOR_API_HASH", "TGCONVERTOR_2FA_PASSWORD"):
        monkeypatch.delenv(name, raising=False)


def _decode_chunked(body: bytes) -> bytes:
    output = bytearray()
    pos = 0
    while pos < len(body):
        line_end = body.find(b"\r\n", pos)
        assert line_end != -1, f"Malformed chunk header at {pos}: {body!r}"
        size = int(body[pos:line_end].decode("ascii"), 16)
        pos = line_end + 2
        if size == 0:
            break
        output.extend(body[pos : pos + size])
        pos += size + 2
    return bytes(output)


def _dispatch_http(
    raw_request: bytes, *, static_dir, output_dir, env_file
) -> tuple[int, dict[str, str], bytes]:
    """Drive WebRequestHandler over an offline socketpair without opening TCP ports."""
    server_sock, client_sock = socket.socketpair()
    fake_server = SimpleNamespace(
        static_dir=static_dir.resolve(),
        output_dir=output_dir,
        env_file=env_file,
    )

    def handle():
        try:
            WebRequestHandler(server_sock, ("127.0.0.1", 0), fake_server)
        finally:
            server_sock.close()

    thread = threading.Thread(target=handle, daemon=True)
    thread.start()
    try:
        client_sock.sendall(raw_request)
        client_sock.shutdown(socket.SHUT_WR)
        chunks = []
        while True:
            part = client_sock.recv(65536)
            if not part:
                break
            chunks.append(part)
    finally:
        client_sock.close()
        thread.join(timeout=5)

    raw_response = b"".join(chunks)
    head, _, body = raw_response.partition(b"\r\n\r\n")
    lines = head.decode("iso-8859-1").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            key, _, value = line.partition(":")
            headers[key.strip().lower()] = value.strip()
    if headers.get("transfer-encoding", "").lower() == "chunked":
        body = _decode_chunked(body)
    return status, headers, body


def test_resolve_api_precedence(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "TGCONVERTOR_API_ID=111111\nTGCONVERTOR_API_HASH=dotenv-hash\nTGCONVERTOR_2FA_PASSWORD=pw\n",
        encoding="utf-8",
    )

    api, source, has_pw = resolve_api(env_file=env_file)
    assert (api.api_id, api.api_hash, source, has_pw) == (111111, "dotenv-hash", "dotenv", True)

    monkeypatch.setenv("TGCONVERTOR_API_ID", "222222")
    api, source, _ = resolve_api(env_file=env_file)
    assert (api.api_id, api.api_hash, source) == (222222, "dotenv-hash", "env")

    api, source, _ = resolve_api(api_id="333333", api_hash="override-hash", env_file=env_file)
    assert (api.api_id, api.api_hash, source) == (333333, "override-hash", "override")

    with pytest.raises(ValidationError, match="both"):
        resolve_api(api_id="333333", api_hash="", env_file=env_file)

    monkeypatch.delenv("TGCONVERTOR_API_ID")
    api, source, has_pw = resolve_api(api_preset="ios", env_file=tmp_path / "missing.env")
    assert (api.api_id, source, has_pw) == (8, "preset", False)


def test_safe_session_filename_and_zip(tmp_path):
    assert safe_session_filename("15550000001.session") == "15550000001.session"
    for bad in ("", "../a.session", "dir/a.session", ".hidden.session", "a.txt", "a\\b.session"):
        with pytest.raises(ValidationError):
            safe_session_filename(bad)

    out = tmp_path / "sessions"
    out.mkdir()
    (out / "1001.session").write_bytes(b"session-one")
    (out / "1002.session").write_bytes(b"session-two")
    (out / "notes.txt").write_text("ignore", encoding="utf-8")

    outside = tmp_path / "secret.session"
    outside.write_bytes(b"outside")
    (out / "link.session").symlink_to(outside)

    listed = list_session_files(out)
    assert {item["name"] for item in listed} == {"1001.session", "1002.session"}
    with pytest.raises(FileNotFoundError):
        resolve_session_file(out, "link.session")

    archive_bytes = build_sessions_zip(out, ["1001.session"])
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        assert archive.namelist() == ["1001.session"]
        assert archive.read("1001.session") == b"session-one"

    all_bytes = build_sessions_zip(out)
    with zipfile.ZipFile(io.BytesIO(all_bytes)) as archive:
        assert set(archive.namelist()) == {"1001.session", "1002.session"}


def test_is_allowed_origin():
    assert is_allowed_origin(None, "127.0.0.1:8765")
    assert is_allowed_origin("http://127.0.0.1:8765", "127.0.0.1:8765")
    assert is_allowed_origin("http://localhost:5173", "127.0.0.1:8765")
    assert is_allowed_origin("tauri://localhost", "127.0.0.1:8765")
    assert is_allowed_origin("http://tauri.localhost", "127.0.0.1:8765")
    assert not is_allowed_origin("https://evil.example", "127.0.0.1:8765")
    assert not is_allowed_origin("javascript:alert(1)", "127.0.0.1:8765")
    assert not is_allowed_origin("tauri://evil.example", "127.0.0.1:8765")


def test_tauri_shell_can_preflight_and_read_api(tmp_path):
    static = tmp_path / "dist"
    static.mkdir()
    (static / "index.html").write_text("<html></html>", encoding="utf-8")
    out = tmp_path / "sessions"
    env_file = tmp_path / ".env"

    # Preflight from the packaged Tauri origin is accepted with CORS headers.
    status, headers, _ = _dispatch_http(
        b"OPTIONS /api/status HTTP/1.1\r\nHost: 127.0.0.1:8765\r\n"
        b"Origin: tauri://localhost\r\nAccess-Control-Request-Method: GET\r\n"
        b"Access-Control-Request-Headers: content-type\r\n\r\n",
        static_dir=static,
        output_dir=out,
        env_file=env_file,
    )
    assert status == 204
    assert headers["access-control-allow-origin"] == "tauri://localhost"
    assert "GET" in headers["access-control-allow-methods"]

    # Cross-site fetch from the shell is allowed, with the response readable.
    status, headers, body = _dispatch_http(
        b"GET /api/status HTTP/1.1\r\nHost: 127.0.0.1:8765\r\n"
        b"Origin: tauri://localhost\r\nSec-Fetch-Site: cross-site\r\n\r\n",
        static_dir=static,
        output_dir=out,
        env_file=env_file,
    )
    assert status == 200
    assert headers["access-control-allow-origin"] == "tauri://localhost"
    assert json.loads(body)["mode"] == "local-server"

    # Other origins still cannot preflight.
    status, _, _ = _dispatch_http(
        b"OPTIONS /api/status HTTP/1.1\r\nHost: 127.0.0.1:8765\r\n"
        b"Origin: https://evil.example\r\nAccess-Control-Request-Method: GET\r\n\r\n",
        static_dir=static,
        output_dir=out,
        env_file=env_file,
    )
    assert status == 403


def test_status_payload_never_leaks_secrets(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "TGCONVERTOR_API_ID=32270444\n"
        "TGCONVERTOR_API_HASH=super-secret-hash\n"
        "TGCONVERTOR_2FA_PASSWORD=super-secret-2fa\n",
        encoding="utf-8",
    )
    payload = build_status_payload(output_dir=tmp_path / "sessions", env_file=env_file)
    serialized = json.dumps(payload)
    assert "super-secret-hash" not in serialized
    assert "super-secret-2fa" not in serialized
    assert payload["configuredApi"]["apiId"] == 32270444
    assert payload["configuredApi"]["source"] == "dotenv"
    assert payload["configuredApi"]["hasDefaultPassword"] is True


async def test_login_account_emits_status_stages(monkeypatch, api, auth_key, tmp_path):
    string = SessionManager(2, auth_key, api=api).to_telethon_string()
    errors = SimpleNamespace(
        PhoneCodeInvalidError=type("PhoneCodeInvalidError", (Exception,), {}),
        PhoneCodeExpiredError=type("PhoneCodeExpiredError", (Exception,), {}),
        SessionPasswordNeededError=type("SessionPasswordNeededError", (Exception,), {}),
        PasswordHashInvalidError=type("PasswordHashInvalidError", (Exception,), {}),
    )
    client = SimpleNamespace(
        connect=AsyncMock(),
        disconnect=AsyncMock(),
        send_code_request=AsyncMock(
            return_value=SimpleNamespace(phone_code_hash="hash", type=SimpleNamespace(length=5))
        ),
        sign_in=AsyncMock(side_effect=[errors.SessionPasswordNeededError(), None]),
        session=SimpleNamespace(save=lambda: string),
    )
    telethon = SimpleNamespace(
        TelegramClient=lambda *args, **kwargs: client,
        sessions=SimpleNamespace(StringSession=lambda: object()),
        errors=errors,
    )
    monkeypatch.setattr(login_module, "_telethon", lambda: telethon)
    monkeypatch.setattr(login_module, "fetch_code", AsyncMock(return_value=CodeResult("12345")))

    stages: list[str] = []
    await login_account(
        "+15550000001",
        "https://code.example",
        api=api,
        output=tmp_path / "account.session",
        password="secret",
        on_status=lambda stage, _msg: stages.append(stage),
    )
    assert stages == [
        "connecting",
        "sending_code",
        "waiting_code",
        "signing_in",
        "verifying_2fa",
        "saving",
    ]


async def test_execute_login_batch_handles_saved_existing_and_failed(tmp_path, monkeypatch):
    out = tmp_path / "sessions"
    out.mkdir()
    (out / "15550000002.session").write_bytes(b"existing-bytes")

    async def fake_login(phone, url, *, api, output, password, on_status=None, **kwargs):
        if on_status:
            on_status("connecting", "Connecting")
            on_status("waiting_code", "Waiting for code (1/3)")
        if phone.endswith("3"):
            raise ValidationError("Code API timed out")
        output.write_bytes(b"fresh-session")
        return output

    monkeypatch.setattr(web_server, "login_account", fake_login)
    batch = prepare_login_batch(
        {
            "accountsText": (
                "+15550000001----https://code.example/one\n"
                "+15550000002----https://code.example/two\n"
                "+15550000003 | 2fa | https://code.example/three\n"
            ),
            "apiId": "12345",
            "apiHash": "0123456789abcdef0123456789abcdef",
        },
        output_dir=out,
        env_file=tmp_path / ".env",
    )

    events: list[dict[str, object]] = []
    summary = await execute_login_batch(batch, emit=events.append)

    assert summary["succeeded"] == 1
    assert summary["skipped"] == 1
    assert summary["failed"] == 1
    assert summary["files"] == ["15550000001.session"]
    assert summary["existingFiles"] == ["15550000002.session"]
    assert (out / "15550000002.session").read_bytes() == b"existing-bytes"
    assert any(e.get("type") == "progress" and e.get("stage") == "waiting_code" for e in events)


async def test_execute_login_batch_stops_on_missing_dependency(tmp_path, monkeypatch):
    async def missing(*args, **kwargs):
        raise MissingDependencyError("Install telethon")

    monkeypatch.setattr(web_server, "login_account", missing)
    batch = prepare_login_batch(
        {
            "accountsText": (
                "+15550000001----https://code.example/one\n"
                "+15550000002----https://code.example/two\n"
            ),
        },
        output_dir=tmp_path / "sessions",
        env_file=tmp_path / ".env",
    )
    events: list[dict[str, object]] = []
    summary = await execute_login_batch(batch, emit=events.append)
    assert summary["failed"] == 1
    assert "Install telethon" in str(summary["error"])
    assert len([e for e in events if e.get("type") == "item"]) == 1


def test_http_routes_status_sessions_zip_and_streaming_login(tmp_path, monkeypatch):
    static = tmp_path / "dist"
    static.mkdir()
    (static / "index.html").write_text("<html><div id='app'></div></html>", encoding="utf-8")
    out = tmp_path / "sessions"
    out.mkdir()
    env_file = tmp_path / ".env"
    env_file.write_text(
        "TGCONVERTOR_API_ID=32270444\nTGCONVERTOR_API_HASH=local-hash\n", encoding="utf-8"
    )

    # GET / serves static index.html
    status, headers, body = _dispatch_http(
        b"GET / HTTP/1.1\r\nHost: 127.0.0.1:8765\r\n\r\n",
        static_dir=static,
        output_dir=out,
        env_file=env_file,
    )
    assert status == 200
    assert "text/html" in headers["content-type"]
    assert b"id='app'" in body

    # GET /api/status returns local-server metadata without hash
    status, _, body = _dispatch_http(
        b"GET /api/status HTTP/1.1\r\nHost: 127.0.0.1:8765\r\n\r\n",
        static_dir=static,
        output_dir=out,
        env_file=env_file,
    )
    assert status == 200
    info = json.loads(body)
    assert info["mode"] == "local-server"
    assert info["configuredApi"]["apiId"] == 32270444
    assert b"local-hash" not in body

    # Cross-origin POST rejected with 403
    status, _, _ = _dispatch_http(
        b"POST /api/login HTTP/1.1\r\nHost: 127.0.0.1:8765\r\nOrigin: https://evil.example\r\nContent-Length: 2\r\n\r\n{}",
        static_dir=static,
        output_dir=out,
        env_file=env_file,
    )
    assert status == 403

    # POST /api/login streams NDJSON and writes session file
    async def fake_login(phone, url, *, api, output, password, on_status=None, **kwargs):
        assert api.api_id == 32270444
        if on_status:
            on_status("connecting", "Connecting")
        output.write_bytes(b"sqlite-session-bytes")
        return output

    monkeypatch.setattr(web_server, "login_account", fake_login)
    req_body = json.dumps({"accountsText": "+15550000001----https://code.example/one"}).encode(
        "utf-8"
    )
    status, headers, body = _dispatch_http(
        (
            f"POST /api/login HTTP/1.1\r\nHost: 127.0.0.1:8765\r\n"
            f"Origin: http://127.0.0.1:8765\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(req_body)}\r\n\r\n"
        ).encode("ascii")
        + req_body,
        static_dir=static,
        output_dir=out,
        env_file=env_file,
    )
    assert status == 200
    assert "application/x-ndjson" in headers["content-type"]
    events = [json.loads(line) for line in body.decode("utf-8").splitlines() if line.strip()]
    assert events[0]["type"] == "start"
    assert events[-1]["type"] == "summary"
    assert events[-1]["succeeded"] == 1
    assert events[-1]["files"] == ["15550000001.session"]

    # GET /api/sessions/<name> downloads the saved file
    status, headers, body = _dispatch_http(
        b"GET /api/sessions/15550000001.session HTTP/1.1\r\nHost: 127.0.0.1:8765\r\n\r\n",
        static_dir=static,
        output_dir=out,
        env_file=env_file,
    )
    assert status == 200
    assert 'filename="15550000001.session"' in headers["content-disposition"]
    assert body == b"sqlite-session-bytes"

    # POST /api/sessions/zip downloads ZIP bundle
    zip_req = json.dumps({"files": ["15550000001.session"]}).encode("utf-8")
    status, headers, body = _dispatch_http(
        (
            f"POST /api/sessions/zip HTTP/1.1\r\nHost: 127.0.0.1:8765\r\n"
            f"Origin: http://127.0.0.1:8765\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(zip_req)}\r\n\r\n"
        ).encode("ascii")
        + zip_req,
        static_dir=static,
        output_dir=out,
        env_file=env_file,
    )
    assert status == 200
    assert headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        assert archive.read("15550000001.session") == b"sqlite-session-bytes"


def test_cli_web_help_and_missing_static_dir(tmp_path):
    help_result = runner.invoke(app, ["web", "--help"])
    assert help_result.exit_code == 0, help_result.output
    assert "--port" in help_result.output
    assert "--output" in help_result.output

    missing = tmp_path / "no-dist"
    with pytest.raises(FileNotFoundError, match="Built web assets"):
        resolve_static_dir(missing)

    result = runner.invoke(app, ["web", "--static-dir", str(missing), "--no-open"])
    assert result.exit_code == 1
    assert "Built web assets not found" in result.stderr
