"""Command-line interface; string output is suitable for piping."""

import asyncio
import os
import sys
import webbrowser
from enum import Enum
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from . import __version__
from .api import API, APIData
from .converter import convert as convert_session
from .converter import load_session
from .exceptions import MissingDependencyError, ValidationError
from .login import login_account, parse_accounts, session_name
from .web_server import build_status_payload, create_server

console = Console(stderr=True, markup=False)
app = typer.Typer(
    name="tgconvertor",
    help="Convert Telegram session files, strings and tdata offline.",
    add_completion=False,
    no_args_is_help=True,
    pretty_exceptions_enable=False,
)


class SessionFormat(str, Enum):
    TELETHON = "telethon"
    PYROGRAM = "pyrogram"
    GRAMJS = "gramjs"
    TDATA = "tdata"


class InputType(str, Enum):
    AUTO = "auto"
    FILE = "file"
    STRING = "string"


class APIType(str, Enum):
    DESKTOP = "desktop"
    ANDROID = "android"
    IOS = "ios"
    MACOS = "macos"


DEFAULT_LOGIN_OUTPUT = Path("sessions")
LOCAL_ENV_FILE = Path(".env")
LOCAL_ENV_KEYS = (
    "TGCONVERTOR_API_ID",
    "TGCONVERTOR_API_HASH",
    "TGCONVERTOR_2FA_PASSWORD",
)


def get_api_type(api: APIType) -> APIData:
    return {
        APIType.DESKTOP: API.TelegramDesktop,
        APIType.ANDROID: API.TelegramAndroid,
        APIType.IOS: API.TelegramIOS,
        APIType.MACOS: API.TelegramMacOS,
    }[api]


def _local_env() -> dict[str, str]:
    """Read supported settings from a .env file in the current directory."""
    try:
        lines = LOCAL_ENV_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    values = {}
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


def _configured_api(api: APIType) -> APIData:
    local = _local_env()
    api_id = os.getenv("TGCONVERTOR_API_ID") or local.get("TGCONVERTOR_API_ID")
    api_hash = os.getenv("TGCONVERTOR_API_HASH") or local.get("TGCONVERTOR_API_HASH")
    if api_id is None and api_hash is None:
        return get_api_type(api)
    if not api_id or not api_hash:
        raise ValidationError(
            "Set both TGCONVERTOR_API_ID and TGCONVERTOR_API_HASH (environment or .env)"
        )
    try:
        return APIData(api_id=int(api_id), api_hash=api_hash)
    except ValueError:
        raise ValidationError("Invalid TGCONVERTOR_API_ID or TGCONVERTOR_API_HASH") from None


def _version(value: bool):
    if value:
        typer.echo(__version__)
        raise typer.Exit()


@app.callback()
def callback(
    version: Annotated[
        bool,
        typer.Option(
            "--version", callback=_version, is_eager=True, help="Print the installed version."
        ),
    ] = False,
):
    pass


@app.command("convert")
def convert(
    source: Annotated[
        str,
        typer.Argument(help="File/directory, session string, or '-' to read a string from stdin."),
    ],
    from_format: Annotated[SessionFormat, typer.Option("--from", "-f", help="Source format.")],
    to_format: Annotated[SessionFormat, typer.Option("--to", "-t", help="Target format.")],
    output: Annotated[
        str | None,
        typer.Option("--output", "-o", help="New file/directory; omit or use 'string' for stdout."),
    ] = None,
    input_type: Annotated[
        InputType, typer.Option("--input-type", help="Override source detection.")
    ] = InputType.AUTO,
    user_id: Annotated[
        int | None,
        typer.Option("--user-id", min=1, help="Owner ID when the source does not store it."),
    ] = None,
    backend: Annotated[
        str, typer.Option("--backend", help="Output SQLite schema: auto, pyrogram, kurigram.")
    ] = "auto",
    api_type: Annotated[
        APIType, typer.Option("--api", "-a", help="Compatibility API preset.")
    ] = APIType.DESKTOP,
    account_index: Annotated[
        int | None,
        typer.Option(
            "--account-index", min=0, help="Zero-based tdata account; defaults to main account."
        ),
    ] = None,
):
    """Convert without contacting Telegram. Existing output paths are refused."""
    try:
        if source == "-":
            source = sys.stdin.read(513).strip()
            input_type = InputType.STRING
        if backend not in ("auto", "pyrogram", "kurigram"):
            raise ValidationError("backend must be auto, pyrogram, or kurigram")
        destination = None if output in (None, "string") else output
        result = asyncio.run(
            convert_session(
                source,
                from_format.value,
                to_format.value,
                destination,
                input_type=input_type.value,
                api=_configured_api(api_type),
                user_id=user_id,
                backend=backend,
                account_index=account_index,
                passcode=os.getenv("TGCONVERTOR_TDATA_PASSCODE", ""),
                output_passcode=os.getenv("TGCONVERTOR_OUTPUT_PASSCODE", ""),
            )
        )
        if isinstance(result, str):
            typer.echo(result)
        else:
            console.print(f"Saved to: {result}")
    except (ValueError, OSError, ImportError) as exc:
        console.print(f"Error: {exc}")
        raise typer.Exit(1) from None


@app.command()
def login(
    accounts: Annotated[
        Path,
        typer.Argument(help="UTF-8 file with 'phone----url' or 'phone | 2fa | url' lines."),
    ],
    output: Annotated[
        Path, typer.Option("--output", "-o", help="Directory for new .session files.")
    ] = DEFAULT_LOGIN_OUTPUT,
    password: Annotated[
        str | None,
        typer.Option(
            "--password",
            "-p",
            envvar="TGCONVERTOR_2FA_PASSWORD",
            help="Two-step verification password for the batch; prompted when omitted.",
        ),
    ] = None,
    api_type: Annotated[
        APIType, typer.Option("--api", "-a", help="Compatibility API preset.")
    ] = APIType.DESKTOP,
    timeout: Annotated[
        float, typer.Option("--timeout", min=1, help="Seconds to wait for each login code.")
    ] = 180.0,
    interval: Annotated[
        float, typer.Option("--interval", min=0.1, help="Seconds between code API checks.")
    ] = 3.0,
):
    """Log in through the SMS code API, then save Telethon .session files (network)."""
    password = password or _local_env().get("TGCONVERTOR_2FA_PASSWORD")
    try:
        entries = parse_accounts(accounts.read_text(encoding="utf-8"))
        api = _configured_api(api_type)
        output.mkdir(parents=True, exist_ok=True)
        targets, paths = [], set()
        for phone, url, account_password in entries:
            path = output / session_name(phone)
            if path in paths:
                raise ValidationError(f"Duplicate phone number in accounts file: {phone}")
            if path.exists() or path.is_symlink():
                raise ValidationError(f"Output already exists: {path}")
            paths.add(path)
            targets.append((phone, url, path, account_password))
    except (ValueError, OSError) as exc:
        console.print(f"Error: {exc}")
        raise typer.Exit(1) from None

    async def run():
        failed = 0
        for phone, url, path, account_password in targets:
            try:
                saved = await login_account(
                    phone,
                    url,
                    api=api,
                    output=path,
                    password=account_password or password,
                    prompt_password=lambda phone=phone: typer.prompt(
                        f"2FA password for {phone}", hide_input=True
                    ),
                    timeout=timeout,
                    interval=interval,
                )
            except MissingDependencyError:
                raise
            except Exception as exc:
                failed += 1
                console.print(f"Failed {phone}: {exc}")
            else:
                console.print(f"Saved {saved}")
        return failed

    try:
        failed = asyncio.run(run())
    except MissingDependencyError as exc:
        console.print(f"Error: {exc}")
        raise typer.Exit(1) from None
    if failed:
        console.print(f"{failed} of {len(targets)} accounts failed")
        raise typer.Exit(1)


@app.command("web")
def web(
    host: Annotated[str, typer.Option("--host", help="Bind address (loopback recommended).")] = (
        "127.0.0.1"
    ),
    port: Annotated[
        int, typer.Option("--port", "-p", min=1, max=65535, help="Port to listen on.")
    ] = (8765),
    output: Annotated[
        Path, typer.Option("--output", "-o", help="Directory for saved .session files.")
    ] = DEFAULT_LOGIN_OUTPUT,
    static_dir: Annotated[
        Path | None,
        typer.Option("--static-dir", help="Built web frontend directory (defaults to web/dist)."),
    ] = None,
    no_open: Annotated[
        bool, typer.Option("--no-open", help="Do not automatically open the browser.")
    ] = False,
):
    """Serve the web workspace locally with phone-number login support (network)."""
    try:
        server = create_server(
            host=host,
            port=port,
            static_dir=static_dir,
            output_dir=output,
            env_file=LOCAL_ENV_FILE,
        )
    except (ValueError, OSError) as exc:
        console.print(f"Error: {exc}")
        raise typer.Exit(1) from None

    actual_host, actual_port = server.server_address[:2]
    display_host = "127.0.0.1" if actual_host in ("0.0.0.0", "") else actual_host
    url = f"http://{display_host}:{actual_port}/"
    status = build_status_payload(output_dir=output, env_file=LOCAL_ENV_FILE)
    api_info = status["configuredApi"]
    console.print(f"TGConvertor web workspace running at {url}")
    console.print(f"Sessions output directory: {output.resolve()}")
    if isinstance(api_info, dict) and api_info.get("apiId"):
        console.print(f"Default API ID: {api_info['apiId']} ({api_info['source']})")
    elif status.get("apiConfigError"):
        console.print(f"Warning: {status['apiConfigError']}")
    if not status.get("telethonInstalled"):
        console.print(
            'Warning: Telethon is not installed; install with: pip install "tgconvertor[telethon]"'
        )
    console.print("Press Ctrl+C to stop.")
    if not no_open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        console.print("\nStopped.")
    finally:
        server.server_close()


@app.command()
def info(
    session_path: Annotated[Path, typer.Argument(help="Session file or tdata directory.")],
    format: Annotated[SessionFormat, typer.Option("--format", "-f")],
    account_index: Annotated[int | None, typer.Option("--account-index", min=0)] = None,
):
    """Inspect local metadata. Authorization keys and strings are never displayed."""
    try:
        session = asyncio.run(
            load_session(
                session_path,
                format.value,
                input_type="file",
                account_index=account_index,
                passcode=os.getenv("TGCONVERTOR_TDATA_PASSCODE", ""),
            )
        )
        table = Table(title="Session information")
        table.add_column("Property")
        table.add_column("Value")
        for key, value in {
            "DC ID": session.dc_id,
            "User ID": session.user_id if session.user_id is not None else "Unknown",
            "API ID (conversion)": session.api_id,
            "Test mode": session.test_mode,
            "Bot": session.is_bot,
            "Authorization": "Not checked (offline)",
        }.items():
            table.add_row(key, str(value))
        console.print(table)
    except (ValueError, OSError, ImportError) as exc:
        console.print(f"Error: {exc}")
        raise typer.Exit(1) from None


@app.command()
def list_formats():
    """List supported input/output formats."""
    table = Table(title="Supported session formats")
    table.add_column("Format")
    table.add_column("Input / output")
    table.add_row("gramjs", "GramJS 2 StringSession strings and UTF-8 text files")
    table.add_row("telethon", "Telethon 1.x SQLite files and strings")
    table.add_row(
        "pyrogram", "Pyrogram 2 / Kurigram SQLite files and strings (user_id required for output)"
    )
    table.add_row(
        "tdata", "Telegram Desktop directories (optional tdata extra; user accounts only)"
    )
    console.print(table)
    console.print("API presets: desktop, android, ios, macos")


def main():
    app()


if __name__ == "__main__":
    main()
