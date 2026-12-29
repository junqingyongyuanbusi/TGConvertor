import io
import sys
import urllib.error
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from typer.testing import CliRunner

from TGConvertor import MissingDependencyError, SessionManager, ValidationError
from TGConvertor import login as login_module
from TGConvertor.__main__ import APIType, _configured_api, _local_env, app
from TGConvertor.login import (
    CodeResult,
    extract_codes,
    fetch_code,
    login_account,
    parse_accounts,
    session_name,
)

runner = CliRunner()


@pytest.fixture(autouse=True)
def clean_login_env(monkeypatch):
    for name in ("TGCONVERTOR_API_ID", "TGCONVERTOR_API_HASH", "TGCONVERTOR_2FA_PASSWORD"):
        monkeypatch.delenv(name, raising=False)


def test_parse_accounts():
    text = """
    # comment
    +15550000001----https://sms.example/api?token=one

    +15550000002 ---- http://sms.example/api?token=two
    +1 (555) 000-0003----https://sms.example/api?token=three
    +15550000004 | 123123 | https://sms.example/#token-four
    +15550000005|https://sms.example/index.html?type=107&apikey=key
    """
    assert parse_accounts(text) == [
        ("+15550000001", "https://sms.example/api?token=one", None),
        ("+15550000002", "http://sms.example/api?token=two", None),
        ("+15550000003", "https://sms.example/api?token=three", None),
        ("+15550000004", "https://sms.example/#token-four", "123123"),
        ("+15550000005", "https://sms.example/index.html?type=107&apikey=key", None),
    ]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "# only a comment",
        "+15550000001",
        "+15550000001----ftp://sms.example",
        "----https://sms.example",
        "+15550000001----",
        "1234----https://sms.example",
        "+1234567890123456----https://sms.example",
        "+15550000001----https://sms.example\n+15550000002",
        "+15550000001 | 123123",
        "+15550000001 | 123123 | ftp://sms.example",
        "+15550000001 |  | ",
    ],
)
def test_parse_accounts_rejects_bad_lines(text):
    with pytest.raises(ValidationError):
        parse_accounts(text)


@pytest.mark.parametrize(
    "phone, expected",
    [("+1 (555) 000-0001", "15550000001.session"), ("628123456789", "628123456789.session")],
)
def test_session_name(phone, expected):
    assert session_name(phone) == expected


def test_session_name_requires_digits():
    with pytest.raises(ValidationError):
        session_name("+")


def test_extract_codes_uses_telegram_length():
    assert extract_codes("old 54321 token 123456789 time 20240101", 5) == ["54321"]
    assert extract_codes("code: 123456", 6) == ["123456"]
    assert extract_codes("nothing here") == []


def test_fetch_text_reads_the_response(monkeypatch):
    seen = {}

    class Response:
        def read(self, size):
            seen["size"] = size
            return "验证码 12345".encode()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def urlopen(request, timeout):
        seen["url"], seen["timeout"] = request.full_url, timeout
        return Response()

    monkeypatch.setattr(login_module.urllib.request, "urlopen", urlopen)

    assert login_module._fetch_text("https://code.example/api?token=x") == "验证码 12345"
    assert seen == {
        "size": login_module.MAX_RESPONSE,
        "url": "https://code.example/api?token=x",
        "timeout": 15,
    }


async def test_fetch_code_waits_for_an_unseen_code(monkeypatch):
    responses = iter(["old 11111", "new 22222"])
    monkeypatch.setattr(login_module, "_fetch_text", lambda url: next(responses))
    code = await fetch_code("https://code.example", seen={"11111"}, timeout=1, interval=0.001)
    assert code.code == "22222"


async def test_fetch_code_retries_transient_failures(monkeypatch):
    calls = []

    def flaky(url):
        calls.append(url)
        if len(calls) == 1:
            raise urllib.error.URLError("temporary")
        return "code 12345"

    monkeypatch.setattr(login_module, "_fetch_text", flaky)
    result = await fetch_code("https://code.example", timeout=1, interval=0.001)
    assert result.code == "12345"
    assert len(calls) == 2


async def test_fetch_code_rejects_permanent_client_error(monkeypatch):
    def forbidden(url):
        raise urllib.error.HTTPError(url, 403, "Forbidden", None, None)

    monkeypatch.setattr(login_module, "_fetch_text", forbidden)
    with pytest.raises(ValidationError, match="403"):
        await fetch_code("https://code.example", timeout=1, interval=0.001)


async def test_fetch_code_retries_rate_limit(monkeypatch):
    def throttled(url):
        raise urllib.error.HTTPError(url, 429, "Too Many Requests", None, None)

    monkeypatch.setattr(login_module, "_fetch_text", throttled)
    with pytest.raises(ValidationError, match="within"):
        await fetch_code("https://code.example", timeout=0.02, interval=0.005)


async def test_fetch_code_uses_fragment_service(monkeypatch):
    calls = []
    responses = iter(
        [
            {"ok": True, "state": "idle", "code": ""},
            {"ok": True, "state": "received", "code": "53124"},
        ]
    )

    def fake_post(url, payload):
        calls.append((url, payload))
        return next(responses)

    monkeypatch.setattr(login_module, "_post_json", fake_post)
    code = await fetch_code("https://code.example/#secret-token", timeout=1, interval=0.001)

    assert code.code == "53124"
    assert calls == [
        ("https://code.example/api/start", {"token": "secret-token", "new_only": False}),
        ("https://code.example/api/start", {"token": "secret-token", "new_only": False}),
    ]


async def test_fetch_code_service_skips_seen_codes(monkeypatch):
    responses = iter(
        [
            {"ok": True, "state": "received", "code": "11111"},
            {"ok": True, "state": "received", "code": "22222"},
        ]
    )
    monkeypatch.setattr(login_module, "_post_json", lambda url, payload: next(responses))
    code = await fetch_code(
        "https://code.example/#token", seen={"11111"}, timeout=1, interval=0.001
    )
    assert code.code == "22222"


async def test_fetch_code_service_restarts_after_timeout_state(monkeypatch):
    calls = []
    responses = iter(
        [
            {"ok": True, "state": "timeout"},
            {"ok": True, "state": "waiting"},
            {"ok": True, "state": "received", "code": "12345"},
        ]
    )

    def fake_post(url, payload):
        calls.append(url)
        return next(responses)

    monkeypatch.setattr(login_module, "_post_json", fake_post)
    code = await fetch_code("https://code.example/#token", timeout=1, interval=0.001)

    assert code.code == "12345"
    assert calls == [
        "https://code.example/api/start",
        "https://code.example/api/start",
        "https://code.example/api/status",
    ]


async def test_fetch_code_service_rejects_blocked_account(monkeypatch):
    monkeypatch.setattr(
        login_module, "_post_json", lambda url, payload: {"ok": True, "state": "banned"}
    )
    with pytest.raises(ValidationError, match="banned"):
        await fetch_code("https://code.example/#token", timeout=1, interval=0.001)


async def test_fetch_code_uses_query_service(monkeypatch):
    calls = []

    def fake_get_json(url):
        calls.append(url)
        return {"status": 1, "msg": "53124", "2fa": "service-two-factor"}

    monkeypatch.setattr(login_module, "_get_json", fake_get_json)
    result = await fetch_code(
        "https://code.example/index.html?type=107&apikey=secret", timeout=1, interval=0.001
    )

    assert result == CodeResult("53124", "service-two-factor")
    assert calls == ["https://code.example/api/code?type=107&apikey=secret"]


async def test_fetch_code_query_service_waits_out_rate_limit(monkeypatch):
    responses = iter([{"status": -1, "msg": "0"}, {"status": 1, "msg": "12345"}])
    monkeypatch.setattr(login_module, "_get_json", lambda url: next(responses))
    result = await fetch_code(
        "https://code.example/?type=107&apikey=secret", timeout=5, interval=0.001
    )
    assert result.code == "12345"


def _response(body):
    class Response:
        def read(self, size):
            return body

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    return Response()


def test_post_json_success(monkeypatch):
    seen = {}

    def urlopen(request, timeout):
        seen["url"], seen["body"], seen["content_type"] = (
            request.full_url,
            request.data,
            request.get_header("Content-type"),
        )
        return _response(b'{"ok": true, "state": "waiting"}')

    monkeypatch.setattr(login_module.urllib.request, "urlopen", urlopen)
    result = login_module._post_json("https://code.example/api/start", {"token": "t"})

    assert result == {"ok": True, "state": "waiting"}
    assert seen["url"] == "https://code.example/api/start"
    assert seen["body"] == b'{"token": "t"}'
    assert seen["content_type"] == "application/json"


def test_post_json_permanent_error_includes_message(monkeypatch):
    def urlopen(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url,
            403,
            "Forbidden",
            None,
            io.BytesIO(b'{"ok": false, "message": "Bad token"}'),
        )

    monkeypatch.setattr(login_module.urllib.request, "urlopen", urlopen)
    with pytest.raises(ValidationError, match="Bad token"):
        login_module._post_json("https://code.example/api/info", {"token": "t"})


def test_post_json_retries_updating_service(monkeypatch):
    def urlopen(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url,
            503,
            "Service Unavailable",
            None,
            io.BytesIO(b'{"ok": false, "error": "service_updating", "message": "Updating"}'),
        )

    monkeypatch.setattr(login_module.urllib.request, "urlopen", urlopen)
    with pytest.raises(login_module._TransientError, match="Updating"):
        login_module._post_json("https://code.example/api/status", {"token": "t"})


def test_post_json_rejects_invalid_body(monkeypatch):
    monkeypatch.setattr(
        login_module.urllib.request, "urlopen", lambda request, timeout: _response(b"<html>")
    )
    with pytest.raises(ValidationError, match="unexpected"):
        login_module._post_json("https://code.example/api/status", {"token": "t"})


def test_missing_telethon(monkeypatch):
    monkeypatch.setitem(sys.modules, "telethon", None)
    with pytest.raises(MissingDependencyError, match="telethon"):
        login_module._telethon()


def _errors():
    return SimpleNamespace(
        PhoneCodeInvalidError=type("PhoneCodeInvalidError", (Exception,), {}),
        PhoneCodeExpiredError=type("PhoneCodeExpiredError", (Exception,), {}),
        SessionPasswordNeededError=type("SessionPasswordNeededError", (Exception,), {}),
        PasswordHashInvalidError=type("PasswordHashInvalidError", (Exception,), {}),
    )


@pytest.fixture
def fake_client(monkeypatch, api, auth_key):
    string = SessionManager(2, auth_key, api=api).to_telethon_string()
    errors = _errors()
    client = SimpleNamespace(
        connect=AsyncMock(),
        disconnect=AsyncMock(),
        send_code_request=AsyncMock(
            return_value=SimpleNamespace(phone_code_hash="hash", type=SimpleNamespace(length=5))
        ),
        sign_in=AsyncMock(),
        session=SimpleNamespace(save=lambda: string),
    )
    telethon = SimpleNamespace(
        TelegramClient=lambda *args, **kwargs: client,
        sessions=SimpleNamespace(StringSession=lambda: object()),
        errors=errors,
    )
    monkeypatch.setattr(login_module, "_telethon", lambda: telethon)
    return client, errors


async def test_login_saves_new_session(fake_client, monkeypatch, api, tmp_path, auth_key):
    client, _ = fake_client
    monkeypatch.setattr(login_module, "fetch_code", AsyncMock(return_value=CodeResult("12345")))
    output = tmp_path / "nested" / "account.session"

    result = await login_account("+15550000001", "https://code.example", api=api, output=output)

    assert result == output
    client.sign_in.assert_awaited_once_with(
        phone="+15550000001", code="12345", phone_code_hash="hash"
    )
    client.disconnect.assert_awaited_once()
    saved = await SessionManager.from_telethon_file(output)
    assert (saved.dc_id, saved.auth_key) == (2, auth_key)


async def test_login_uses_code_length_from_telegram(fake_client, monkeypatch, api, tmp_path):
    client, _ = fake_client
    client.send_code_request.return_value = SimpleNamespace(
        phone_code_hash="hash", type=SimpleNamespace(length=6)
    )
    fetch = AsyncMock(return_value=CodeResult("123456"))
    monkeypatch.setattr(login_module, "fetch_code", fetch)

    await login_account(
        "+15550000001", "https://code.example", api=api, output=tmp_path / "account.session"
    )

    assert fetch.await_args.kwargs["length"] == 6


async def test_login_defaults_code_length_without_telegram_hint(
    fake_client, monkeypatch, api, tmp_path
):
    client, _ = fake_client
    client.send_code_request.return_value = SimpleNamespace(phone_code_hash="hash", type=object())
    fetch = AsyncMock(return_value=CodeResult("12345"))
    monkeypatch.setattr(login_module, "fetch_code", fetch)

    await login_account(
        "+15550000001", "https://code.example", api=api, output=tmp_path / "account.session"
    )

    assert fetch.await_args.kwargs["length"] == 5


async def test_login_retries_a_rejected_code(fake_client, monkeypatch, api, tmp_path):
    client, errors = fake_client
    client.sign_in.side_effect = [errors.PhoneCodeInvalidError(), None]
    fetch = AsyncMock(side_effect=[CodeResult("11111"), CodeResult("22222")])
    monkeypatch.setattr(login_module, "fetch_code", fetch)

    await login_account(
        "+15550000001", "https://code.example", api=api, output=tmp_path / "account.session"
    )

    assert [call.kwargs["code"] for call in client.sign_in.await_args_list] == ["11111", "22222"]
    assert "11111" in fetch.await_args_list[1].kwargs["seen"]


async def test_login_retries_an_expired_code(fake_client, monkeypatch, api, tmp_path):
    client, errors = fake_client
    client.sign_in.side_effect = [errors.PhoneCodeExpiredError(), None]
    fetch = AsyncMock(side_effect=[CodeResult("11111"), CodeResult("22222")])
    monkeypatch.setattr(login_module, "fetch_code", fetch)

    await login_account(
        "+15550000001", "https://code.example", api=api, output=tmp_path / "account.session"
    )

    assert [call.kwargs["code"] for call in client.sign_in.await_args_list] == ["11111", "22222"]


async def test_login_uses_supplied_two_step_password(fake_client, monkeypatch, api, tmp_path):
    client, errors = fake_client
    client.sign_in.side_effect = [errors.SessionPasswordNeededError(), None]
    monkeypatch.setattr(login_module, "fetch_code", AsyncMock(return_value=CodeResult("12345")))

    await login_account(
        "+15550000001",
        "https://code.example",
        api=api,
        output=tmp_path / "account.session",
        password="secret",
    )

    assert client.sign_in.await_args_list[-1].kwargs == {"password": "secret"}


async def test_login_uses_two_step_password_from_service(fake_client, monkeypatch, api, tmp_path):
    client, errors = fake_client
    client.sign_in.side_effect = [errors.SessionPasswordNeededError(), None]
    monkeypatch.setattr(
        login_module,
        "fetch_code",
        AsyncMock(return_value=CodeResult("12345", "service-two-factor")),
    )

    await login_account(
        "+15550000001", "https://code.example", api=api, output=tmp_path / "account.session"
    )

    assert client.sign_in.await_args_list[-1].kwargs == {"password": "service-two-factor"}


async def test_login_prompts_for_two_step_password(fake_client, monkeypatch, api, tmp_path):
    client, errors = fake_client
    client.sign_in.side_effect = [errors.SessionPasswordNeededError(), None]
    monkeypatch.setattr(login_module, "fetch_code", AsyncMock(return_value=CodeResult("12345")))

    await login_account(
        "+15550000001",
        "https://code.example",
        api=api,
        output=tmp_path / "account.session",
        prompt_password=lambda: "typed",
    )

    assert client.sign_in.await_args_list[-1].kwargs == {"password": "typed"}


async def test_login_requires_two_step_password(fake_client, monkeypatch, api, tmp_path):
    client, errors = fake_client
    client.sign_in.side_effect = errors.SessionPasswordNeededError()
    monkeypatch.setattr(login_module, "fetch_code", AsyncMock(return_value=CodeResult("12345")))
    output = tmp_path / "account.session"

    with pytest.raises(ValidationError, match="Two-step"):
        await login_account("+15550000001", "https://code.example", api=api, output=output)

    assert not output.exists()
    client.disconnect.assert_awaited_once()


async def test_login_rejects_wrong_two_step_password(fake_client, monkeypatch, api, tmp_path):
    client, errors = fake_client
    client.sign_in.side_effect = [
        errors.SessionPasswordNeededError(),
        errors.PasswordHashInvalidError(),
    ]
    monkeypatch.setattr(login_module, "fetch_code", AsyncMock(return_value=CodeResult("12345")))

    with pytest.raises(ValidationError, match="rejected"):
        await login_account(
            "+15550000001",
            "https://code.example",
            api=api,
            output=tmp_path / "account.session",
            password="wrong",
        )


async def test_login_gives_up_after_repeated_invalid_codes(fake_client, monkeypatch, api, tmp_path):
    client, errors = fake_client
    client.sign_in.side_effect = errors.PhoneCodeInvalidError()
    fetch = AsyncMock(side_effect=[CodeResult("11111"), CodeResult("22222"), CodeResult("33333")])
    monkeypatch.setattr(login_module, "fetch_code", fetch)

    with pytest.raises(ValidationError, match="every"):
        await login_account(
            "+15550000001", "https://code.example", api=api, output=tmp_path / "a.session"
        )

    assert fetch.await_count == 3
    client.disconnect.assert_awaited_once()


async def test_login_refuses_existing_output_before_connecting(monkeypatch, api, tmp_path):
    output = tmp_path / "account.session"
    output.write_bytes(b"keep")

    def unexpected():
        pytest.fail("Telethon must not be imported when the output exists")

    monkeypatch.setattr(login_module, "_telethon", unexpected)
    with pytest.raises(FileExistsError):
        await login_account("+15550000001", "https://code.example", api=api, output=output)
    assert output.read_bytes() == b"keep"


async def test_login_disconnects_on_send_code_failure(fake_client, api, tmp_path):
    client, _ = fake_client
    client.send_code_request.side_effect = RuntimeError("network down")

    with pytest.raises(RuntimeError, match="network down"):
        await login_account(
            "+15550000001", "https://code.example", api=api, output=tmp_path / "a.session"
        )

    client.disconnect.assert_awaited_once()


async def test_login_disconnects_when_connect_fails(fake_client, api, tmp_path):
    client, _ = fake_client
    client.connect.side_effect = ConnectionError("offline")

    with pytest.raises(ConnectionError):
        await login_account(
            "+15550000001", "https://code.example", api=api, output=tmp_path / "a.session"
        )

    client.disconnect.assert_awaited_once()


def test_cli_login_help():
    result = runner.invoke(app, ["login", "--help"])
    assert result.exit_code == 0, result.output
    assert "--password" in result.output
    assert "phone----" in result.output


def test_cli_login_saves_batch(tmp_path, monkeypatch):
    accounts = tmp_path / "accounts.txt"
    accounts.write_text(
        "# comment\n+15550000001----https://code.example/api?token=one\n", encoding="utf-8"
    )
    saved = []

    async def fake_login(phone, url, *, output, **kwargs):
        saved.append((phone, url, output))
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("session", encoding="utf-8")
        return output

    monkeypatch.setattr("TGConvertor.__main__.login_account", fake_login)
    result = runner.invoke(app, ["login", str(accounts), "-o", str(tmp_path / "out")])

    assert result.exit_code == 0, result.output
    assert "Saved" in result.stderr
    assert saved == [
        (
            "+15550000001",
            "https://code.example/api?token=one",
            tmp_path / "out" / "15550000001.session",
        )
    ]


def test_cli_login_continues_after_failure(tmp_path, monkeypatch):
    accounts = tmp_path / "accounts.txt"
    accounts.write_text(
        "+15550000001----https://code.example/one\n+15550000002----https://code.example/two\n",
        encoding="utf-8",
    )

    async def fake_login(phone, url, *, output, **kwargs):
        if phone.endswith("1"):
            raise RuntimeError("no code")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("session", encoding="utf-8")
        return output

    monkeypatch.setattr("TGConvertor.__main__.login_account", fake_login)
    result = runner.invoke(app, ["login", str(accounts), "-o", str(tmp_path / "out")])

    assert result.exit_code == 1
    assert "Failed +15550000001" in result.stderr
    assert "Saved" in result.stderr
    assert "1 of 2 accounts failed" in result.stderr


def test_cli_login_missing_dependency(tmp_path, monkeypatch):
    accounts = tmp_path / "accounts.txt"
    accounts.write_text("+15550000001----https://code.example\n", encoding="utf-8")

    async def fake_login(*args, **kwargs):
        raise MissingDependencyError("Install telethon")

    monkeypatch.setattr("TGConvertor.__main__.login_account", fake_login)
    result = runner.invoke(app, ["login", str(accounts), "-o", str(tmp_path / "out")])

    assert result.exit_code == 1
    assert "Error: Install telethon" in result.stderr


def test_cli_login_rejects_bad_input_and_existing_output(tmp_path):
    bad = tmp_path / "bad.txt"
    bad.write_text("+15550000001\n", encoding="utf-8")
    result = runner.invoke(app, ["login", str(bad), "-o", str(tmp_path / "out")])
    assert result.exit_code == 1
    assert "expected phone----" in result.stderr

    good = tmp_path / "good.txt"
    good.write_text("+15550000001----https://code.example\n", encoding="utf-8")
    existing = tmp_path / "out" / "15550000001.session"
    existing.parent.mkdir()
    existing.write_bytes(b"keep")
    result = runner.invoke(app, ["login", str(good), "-o", str(tmp_path / "out")])
    assert result.exit_code == 1
    assert "already exists" in result.stderr
    assert existing.read_bytes() == b"keep"


def test_cli_login_pipe_format_uses_account_password(tmp_path, monkeypatch):
    accounts = tmp_path / "accounts.txt"
    accounts.write_text("+15550000001 | 123123 | https://code.example/#token\n", encoding="utf-8")
    captured = {}

    async def fake_login(phone, url, *, output, password, **kwargs):
        captured["password"] = password
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("session", encoding="utf-8")
        return output

    monkeypatch.setattr("TGConvertor.__main__.login_account", fake_login)
    result = runner.invoke(
        app,
        [
            "login",
            str(accounts),
            "-o",
            str(tmp_path / "out"),
            "--password",
            "batch-password",
        ],
    )

    assert result.exit_code == 0, result.output
    assert captured["password"] == "123123"


def test_cli_login_rejects_duplicate_numbers(tmp_path):
    accounts = tmp_path / "accounts.txt"
    accounts.write_text(
        "+15550000001----https://code.example/one\n+1 (555) 000-0001----https://code.example/two\n",
        encoding="utf-8",
    )
    result = runner.invoke(app, ["login", str(accounts), "-o", str(tmp_path / "out")])
    assert result.exit_code == 1
    assert "Duplicate" in result.stderr


def test_local_env_parser(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "# comment\n"
        'export TGCONVERTOR_API_ID="123456"\n'
        "TGCONVERTOR_API_HASH='local-hash'\n"
        "OTHER_SETTING=ignored\n",
        encoding="utf-8",
    )
    assert _local_env() == {
        "TGCONVERTOR_API_ID": "123456",
        "TGCONVERTOR_API_HASH": "local-hash",
    }


def test_local_env_api_credentials(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "TGCONVERTOR_API_ID=123456\nTGCONVERTOR_API_HASH=local-hash\n", encoding="utf-8"
    )
    api = _configured_api(APIType.DESKTOP)
    assert (api.api_id, api.api_hash) == (123456, "local-hash")


def test_environment_overrides_local_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "TGCONVERTOR_API_ID=111111\nTGCONVERTOR_API_HASH=local-hash\n", encoding="utf-8"
    )
    monkeypatch.setenv("TGCONVERTOR_API_ID", "222222")
    api = _configured_api(APIType.DESKTOP)
    assert (api.api_id, api.api_hash) == (222222, "local-hash")


def test_local_env_requires_both_credentials(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("TGCONVERTOR_API_ID=123456\n", encoding="utf-8")
    with pytest.raises(ValidationError, match="both"):
        _configured_api(APIType.DESKTOP)


def test_local_env_without_file_uses_preset(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert _configured_api(APIType.DESKTOP).api_id == 2040


def test_cli_login_uses_local_env_settings(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "TGCONVERTOR_API_ID=32270444\n"
        "TGCONVERTOR_API_HASH=local-hash\n"
        "TGCONVERTOR_2FA_PASSWORD=test-two-factor\n",
        encoding="utf-8",
    )
    accounts = tmp_path / "accounts.txt"
    accounts.write_text("+15550000001----https://code.example\n", encoding="utf-8")
    captured = {}

    async def fake_login(phone, url, *, api, password, output, **kwargs):
        captured["api"] = (api.api_id, api.api_hash)
        captured["password"] = password
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("session", encoding="utf-8")
        return output

    monkeypatch.setattr("TGConvertor.__main__.login_account", fake_login)
    result = runner.invoke(app, ["login", str(accounts), "-o", str(tmp_path / "out")])

    assert result.exit_code == 0, result.output
    assert captured == {"api": (32270444, "local-hash"), "password": "test-two-factor"}
