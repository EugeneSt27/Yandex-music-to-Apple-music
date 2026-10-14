import asyncio
from pathlib import Path

import truststore
import typer

from music_transfer.config import Settings
from music_transfer.errors import TransferError
from music_transfer.pipeline.export import save_snapshot
from music_transfer.providers.apple.web import authenticate, load_credentials, probe
from music_transfer.providers.yandex.adapter import YandexSource
from music_transfer.storage.credentials import load_token, save_token

# Application entry point: use system roots, including configured corporate CAs.
truststore.inject_into_ssl()

app = typer.Typer(
    no_args_is_help=True,
    pretty_exceptions_enable=False,
    help="Экспорт медиатеки Яндекса. Apple web-интеграция в разработке.",
)


@app.command()
def providers() -> None:
    """Show planned integrations, not verified API capabilities."""
    typer.echo("yandex: экспорт реализован; проверка на аккаунте требуется")
    typer.echo("apple: destination adapter - planned")
    typer.echo("spotify: future source/destination adapter")


@app.command()
def probe_yandex() -> None:
    """Прочитать коллекцию и показать количества без сохранения снимка."""
    snapshot = read_yandex()
    typer.echo(snapshot_summary(snapshot))


def snapshot_summary(snapshot) -> str:
    playlist_tracks = sum(len(playlist.tracks) for playlist in snapshot.playlists)
    ugc_tracks = sum(track.is_user_uploaded is True for track in snapshot.liked_tracks)
    return (
        f"Треки: {len(snapshot.liked_tracks)}, плейлисты: {len(snapshot.playlists)}, "
        f"позиции в плейлистах: {playlist_tracks}, артисты: {len(snapshot.favorite_artists)}, "
        f"альбомы: {len(snapshot.liked_albums)}, пользовательские треки: {ugc_tracks}"
    )


def read_yandex():
    try:
        settings = Settings()
        token = (
            settings.yandex_token.get_secret_value()
            if settings.yandex_token
            else load_token("yandex")
        )
        if not token:
            raise TransferError("Сначала выполните auth-yandex.")
        def progress(stage: str, completed: int, total: int | None) -> None:
            suffix = f"{completed}/{total}" if total is not None else str(completed)
            typer.echo(f"{stage}: {suffix}")

        return asyncio.run(YandexSource(token).export_snapshot(progress))
    except TransferError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None


@app.command()
def auth_yandex() -> None:
    """Войти через страницу Яндекса; токен сохраняется в системном хранилище."""
    typer.echo(
        "Если для вашего аккаунта нужен VPN с выходом в России, включите его до входа. "
        "Он должен охватывать браузер и это приложение; сохраняйте соединение до завершения."
    )
    try:
        from yandex_music import Client

        def on_code(code):
            typer.echo(f"Откройте {code.verification_url} и введите код {code.user_code}")
            typer.echo(
                f"Код действует не более {code.expires_in} секунд. "
                "Используйте только код текущей попытки."
            )

        token = Client().device_auth(on_code=on_code)
        save_token("yandex", token.access_token)
        typer.echo("Вход сохранён. Токен не выводится.")
    except TransferError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    except Exception:  # noqa: BLE001 - SDK errors may contain authentication secrets.
        typer.echo(
            "Вход не завершён. Проверьте VPN и соединение, затем запустите auth-yandex "
            "для получения нового кода. Код этой попытки больше не используйте.",
            err=True,
        )
        raise typer.Exit(1) from None


@app.command()
def export_yandex(output: Path | None = None) -> None:
    """Сохранить полный снимок коллекции в JSON."""
    snapshot = read_yandex()
    path = output or Settings().data_dir / (
        "yandex-" + snapshot.captured_at.strftime("%Y%m%d-%H%M%S-%f") + ".json"
    )
    try:
        save_snapshot(snapshot, path)
    except OSError:
        typer.echo("Не удалось сохранить снимок. Проверьте путь и свободное место.", err=True)
        raise typer.Exit(1) from None
    typer.echo(f"Снимок сохранён: {path.resolve()}")
    typer.echo(snapshot_summary(snapshot))


@app.command()
def auth_apple() -> None:
    """Open the dedicated local Chrome profile for Apple Music sign-in."""
    try:
        asyncio.run(authenticate(Settings().apple_profile_dir))
        typer.echo("Apple web-сессия сохранена в системном хранилище.")
    except TransferError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None


@app.command()
def probe_apple() -> None:
    """Check Apple storefront and library access without writing data."""
    try:
        credentials = load_credentials()
        if not credentials:
            raise TransferError("Сначала выполните auth-apple.")
        result = probe(credentials)
        typer.echo(f"Apple Music: storefront {result.storefront}; доступ к библиотеке подтверждён.")
    except TransferError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
