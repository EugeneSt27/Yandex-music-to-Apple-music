import asyncio
import json
from pathlib import Path
from typing import Annotated

import truststore
import typer

from music_transfer.config import Settings
from music_transfer.errors import TransferError
from music_transfer.pipeline.apply_recovery import apply_recovery
from music_transfer.pipeline.export import load_snapshot, save_snapshot
from music_transfer.pipeline.importing import run_transfer
from music_transfer.pipeline.manual_apply import apply_manual_review
from music_transfer.pipeline.manual_checklist import build_manual_checklist
from music_transfer.pipeline.matching import MatchPreferences
from music_transfer.pipeline.pilot import (
    run_pilot,
    save_report,
    save_report_markdown,
    select_playlist,
    unique_tracks,
)
from music_transfer.pipeline.playlists import (
    format_playlist_summary,
    select_named_playlist,
    transfer_playlist,
)
from music_transfer.pipeline.recovery import run_recovery
from music_transfer.pipeline.review import build_review
from music_transfer.pipeline.sample import QUOTAS, select_sample
from music_transfer.pipeline.thorough import run_thorough_transfer
from music_transfer.providers.apple.web import authenticate, load_credentials, probe
from music_transfer.providers.yandex.adapter import YandexSource
from music_transfer.storage.credentials import load_token, save_token

# Application entry point: use system roots, including configured corporate CAs.
truststore.inject_into_ssl()

app = typer.Typer(
    no_args_is_help=True,
    pretty_exceptions_enable=False,
    help="Перенос песен из Яндекс Музыки в Apple Music.",
)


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
        token = load_token("yandex")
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
    """Войти в Apple Music через отдельное локальное окно Chrome."""
    try:
        asyncio.run(authenticate(Settings().apple_profile_dir))
        typer.echo("Apple web-сессия сохранена в системном хранилище.")
    except TransferError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None


@app.command()
def probe_apple() -> None:
    """Проверить доступ к Apple Music без изменения медиатеки."""
    try:
        credentials = load_credentials()
        if not credentials:
            raise TransferError("Сначала выполните auth-apple.")
        result = probe(credentials)
        typer.echo(f"Apple Music: storefront {result.storefront}; доступ к библиотеке подтверждён.")
    except TransferError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None


def playlist_snapshot(path: Path | None):
    if path is None:
        snapshots = list(Settings().data_dir.glob("yandex-*.json"))
        if not snapshots:
            raise TransferError("Снимок Яндекса не найден; выполните export-yandex.")
        path = max(snapshots, key=lambda item: item.stat().st_mtime)
    return load_snapshot(path)


@app.command()
def list_playlists(
    snapshot: Annotated[
        Path | None, typer.Option(help="JSON-снимок Яндекса; по умолчанию последний.")
    ] = None,
) -> None:
    """Показать названия, ID и размеры плейлистов в снимке Яндекса."""
    try:
        source = playlist_snapshot(snapshot)
        typer.echo(f"Снимок от {source.captured_at.isoformat()}; для обновления: export-yandex.")
        for playlist in source.playlists:
            typer.echo(f"{playlist.name}\tID: {playlist.ref.id}\tтреков: {len(playlist.tracks)}")
        if not source.playlists:
            typer.echo("В снимке нет плейлистов.")
    except (TransferError, OSError, ValueError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None


def _match_preferences(
    settings: Settings, prefer_explicit: bool | None, prefer_deluxe: bool | None
) -> MatchPreferences:
    return MatchPreferences(
        prefer_explicit=settings.prefer_explicit if prefer_explicit is None else prefer_explicit,
        prefer_deluxe=settings.prefer_deluxe if prefer_deluxe is None else prefer_deluxe,
    )


def _should_report(completed: int, total: int, step: int = 50) -> bool:
    return completed == total or (step > 0 and completed % step == 0)


@app.command("transfer-playlist")
def transfer_playlist_cmd(
    name: Annotated[str | None, typer.Option(help="Полное название без учёта регистра.")] = None,
    playlist_id: Annotated[
        str | None, typer.Option(help="ID вместо названия, если названия повторяются.")
    ] = None,
    snapshot: Annotated[
        Path | None, typer.Option(help="JSON-снимок Яндекса; по умолчанию последний.")
    ] = None,
    execute: Annotated[bool, typer.Option(help="Создать плейлист в Apple Music.")] = False,
    thorough: Annotated[
        bool | None,
        typer.Option(
            "--thorough/--no-thorough",
            help="Полный поиск вариантов и проверка каталога (по умолчанию из настроек).",
        ),
    ] = None,
    allow_alternates: Annotated[
        bool | None,
        typer.Option(
            "--allow-alternates/--no-allow-alternates",
            help="Принять другую версию песни того же исполнителя.",
        ),
    ] = None,
    deep_search: Annotated[
        bool | None,
        typer.Option(
            "--deep-search/--no-deep-search",
            help="Расширить прямой поиск в каталоге Apple.",
        ),
    ] = None,
    prefer_explicit: Annotated[
        bool | None,
        typer.Option(
            "--prefer-explicit/--no-prefer-explicit",
            help="Предпочитать версию без цензуры (Explicit / E).",
        ),
    ] = None,
    prefer_deluxe: Annotated[
        bool | None,
        typer.Option(
            "--prefer-deluxe/--no-prefer-deluxe",
            help="Предпочитать треки из Deluxe-издания альбома.",
        ),
    ] = None,
) -> None:
    """Перенести отдельный плейлист по названию; без --execute только отчёт."""
    try:
        settings = Settings.load()
        source = playlist_snapshot(snapshot)
        playlist = select_named_playlist(source, name, playlist_id)
        credentials = load_credentials()
        if not credentials:
            raise TransferError("Сначала выполните auth-apple.")
        use_thorough = settings.playlist_thorough if thorough is None else thorough
        use_alternates = (
            (settings.playlist_allow_alternates if allow_alternates is None else allow_alternates)
            if use_thorough
            else False
        )
        use_deep = (
            (settings.playlist_deep_search if deep_search is None else deep_search)
            if use_thorough
            else False
        )
        preferences = _match_preferences(settings, prefer_explicit, prefer_deluxe)
        unique_count = len(unique_tracks(playlist, len(playlist.tracks)))
        stages = 3 if (use_thorough and use_deep) else 2 if use_thorough else 1
        typer.echo(
            f"Плейлист «{playlist.name}»: {len(playlist.tracks)} позиций "
            f"(уникальных треков: {unique_count})."
        )

        def on_stage1(completed: int, total: int) -> None:
            if _should_report(completed, total, 50):
                typer.echo(
                    f"Этап 1/{stages} · Базовый поиск в iTunes: {completed}/{total} треков"
                )

        def on_discovery(completed: int, total: int, requests: int) -> None:
            if _should_report(completed, total, 50):
                typer.echo(
                    f"Этап 2/{stages} · Расширенный поиск для ненайденных: "
                    f"{completed}/{total} треков (новых запросов iTunes: {requests})"
                )

        def on_verification(completed: int, total: int, available: int) -> None:
            if _should_report(completed, total, 1500):
                typer.echo(
                    f"Этап 2/{stages} · Проверка кандидатов в каталоге Apple: "
                    f"{completed}/{total} ID (доступно в регионе: {available})"
                )

        def on_deep(completed: int, total: int, requests: int) -> None:
            if _should_report(completed, total, 50):
                typer.echo(
                    f"Этап 3/{stages} · Прямой поиск в Apple Music для оставшихся: "
                    f"{completed}/{total} треков (новых запросов: {requests})"
                )

        output, apple_id = transfer_playlist(
            source,
            playlist,
            credentials,
            settings.data_dir,
            execute,
            on_stage1,
            thorough=use_thorough,
            allow_alternates=use_alternates,
            deep_search=use_deep,
            preferences=preferences,
            discovery_progress=on_discovery,
            verification_progress=on_verification,
            deep_progress=on_deep,
        )
        if output.exists():
            typer.echo(format_playlist_summary(json.loads(output.read_text(encoding="utf-8"))))
        typer.echo(f"Отчёт о совпадениях и пропусках: {output.resolve()}")
        typer.echo(f"Для просмотра: {output.with_suffix('.md').resolve()}")
        if apple_id:
            typer.echo(f"Плейлист создан ранее или в этом запуске. ID Apple: {apple_id}")
        else:
            typer.echo("Предварительный просмотр. Для создания повторите команду с --execute.")
    except (TransferError, OSError, ValueError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None


@app.command()
def match_playlist(
    snapshot: Annotated[
        Path | None, typer.Option(help="JSON-снимок Яндекса; по умолчанию последний.")
    ] = None,
    playlist_id: Annotated[
        str | None, typer.Option(help="ID плейлиста; по умолчанию короткий собственный.")
    ] = None,
    limit: Annotated[int, typer.Option(min=1, max=100, help="Число первых позиций.")] = 10,
    prefer_explicit: Annotated[
        bool | None,
        typer.Option("--prefer-explicit/--no-prefer-explicit", help="Предпочитать версию Explicit (E)."),
    ] = None,
    prefer_deluxe: Annotated[
        bool | None,
        typer.Option("--prefer-deluxe/--no-prefer-deluxe", help="Предпочитать Deluxe-альбом."),
    ] = None,
) -> None:
    """Проверить совпадения без изменения медиатеки Apple Music."""
    try:
        settings = Settings.load()
        data_dir = settings.data_dir
        if snapshot is None:
            snapshots = list(data_dir.glob("yandex-*.json"))
            if not snapshots:
                raise TransferError("Снимок Яндекса не найден; выполните export-yandex.")
            snapshot = max(snapshots, key=lambda path: path.stat().st_mtime)
        source = load_snapshot(snapshot)
        playlist = select_playlist(source, playlist_id)
        credentials = load_credentials()
        if not credentials:
            raise TransferError("Сначала выполните auth-apple.")
        typer.echo(f"Проверка плейлиста «{playlist.name}»: до {limit} позиций.")
        report = run_pilot(
            source,
            playlist,
            credentials,
            data_dir / "search-cache.sqlite",
            limit,
            preferences=_match_preferences(settings, prefer_explicit, prefer_deluxe),
        )
        report_path = data_dir / "match-pilot.json"
        save_report(report, report_path)
        markdown_path = report_path.with_suffix(".md")
        save_report_markdown(report, markdown_path)
        typer.echo(
            f"Готово за {report['elapsed_seconds']} с: {report['statuses']}. "
            f"iTunes запросов: {report['itunes_calls']}; кэш: {report['cache_hits']}; "
            f"Apple проверки: {report['apple_lookup_calls']}; "
            f"Apple поиск: {report['apple_search_calls']}."
        )
        typer.echo(f"Отчёт: {report_path.resolve()}")
        typer.echo(f"Для просмотра: {markdown_path.resolve()}")
    except (TransferError, OSError, ValueError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None


@app.command()
def match_sample(
    snapshot: Annotated[
        Path | None, typer.Option(help="JSON-снимок Яндекса; по умолчанию последний.")
    ] = None,
) -> None:
    """Проверить смешанную диагностическую выборку из 40 треков без записи в Apple."""
    try:
        settings = Settings.load()
        data_dir = settings.data_dir
        if snapshot is None:
            snapshots = list(data_dir.glob("yandex-*.json"))
            if not snapshots:
                raise TransferError("Снимок Яндекса не найден; выполните export-yandex.")
            snapshot = max(snapshots, key=lambda path: path.stat().st_mtime)
        source = load_snapshot(snapshot)
        selection = select_sample(source)
        credentials = load_credentials()
        if not credentials:
            raise TransferError("Сначала выполните auth-apple.")
        typer.echo("Проверка смешанной выборки: 40 треков, без изменений в Apple Music.")

        def progress(completed: int, total: int) -> None:
            if completed % 5 == 0 or completed == total:
                typer.echo(f"Кандидаты iTunes: {completed}/{total}")

        report = run_pilot(
            source,
            selection.playlist,
            credentials,
            data_dir / "search-cache.sqlite",
            40,
            progress,
            preferences=_match_preferences(settings, None, None),
        )
        report["sample_groups"] = selection.groups
        report["sample_quotas"] = QUOTAS
        report_path = data_dir / "match-sample.json"
        save_report(report, report_path)
        markdown_path = report_path.with_suffix(".md")
        save_report_markdown(report, markdown_path)
        typer.echo(
            f"Готово за {report['elapsed_seconds']} с: {report['statuses']}. "
            f"iTunes запросов: {report['itunes_calls']}; кэш: {report['cache_hits']}; "
            f"Apple проверки: {report['apple_lookup_calls']}."
        )
        typer.echo(f"Отчёт: {report_path.resolve()}")
        typer.echo(f"Для просмотра: {markdown_path.resolve()}")
    except (TransferError, OSError, ValueError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None


@app.command()
def transfer_songs(
    snapshot: Annotated[
        Path | None, typer.Option(help="JSON-снимок Яндекса; по умолчанию последний.")
    ] = None,
    limit: Annotated[
        int | None, typer.Option(min=1, help="Для пробного запуска: число любимых песен.")
    ] = None,
    thorough: Annotated[
        bool, typer.Option(help="Полный поиск вариантов, проверка каталога и безопасное добавление.")
    ] = False,
    allow_alternates: Annotated[
        bool, typer.Option(help="Принять другую версию песни того же исполнителя; только с --thorough.")
    ] = False,
    deep_search: Annotated[
        bool, typer.Option(help="Расширить прямой поиск в каталоге Apple; только с --thorough.")
    ] = False,
    prefer_explicit: Annotated[
        bool | None,
        typer.Option("--prefer-explicit/--no-prefer-explicit", help="Предпочитать версию Explicit (E)."),
    ] = None,
    prefer_deluxe: Annotated[
        bool | None,
        typer.Option("--prefer-deluxe/--no-prefer-deluxe", help="Предпочитать Deluxe-альбом."),
    ] = None,
) -> None:
    """Перенести любимые песни; пропуски и ошибки записать в CSV."""
    try:
        settings = Settings.load()
        data_dir = settings.data_dir
        if snapshot is None:
            snapshots = list(data_dir.glob("yandex-*.json"))
            if not snapshots:
                raise TransferError("Снимок Яндекса не найден; выполните export-yandex.")
            snapshot = max(snapshots, key=lambda path: path.stat().st_mtime)
        snapshot_bytes = snapshot.read_bytes()
        source = load_snapshot(snapshot)
        credentials = load_credentials()
        if not credentials:
            raise TransferError("Сначала выполните auth-apple.")
        if thorough and limit is not None:
            raise TransferError("Для --thorough не используйте --limit: нужен полный журнал снимка.")
        if allow_alternates and not thorough:
            raise TransferError("--allow-alternates используется только с --thorough.")
        if deep_search and not thorough:
            raise TransferError("--deep-search используется только с --thorough.")
        preferences = _match_preferences(settings, prefer_explicit, prefer_deluxe)
        typer.echo(f"Перенос любимых песен: {len(source.liked_tracks)} в снимке.")

        if thorough:
            def on_songs_discovery(completed: int, total: int, requests: int) -> None:
                if _should_report(completed, total, 50):
                    typer.echo(
                        f"Расширенный поиск для ненайденных: {completed}/{total} треков "
                        f"(новых запросов iTunes: {requests})"
                    )

            def on_songs_verification(completed: int, total: int, available: int) -> None:
                if _should_report(completed, total, 1500):
                    typer.echo(
                        f"Проверка кандидатов в каталоге Apple: {completed}/{total} ID "
                        f"(доступно в регионе: {available})"
                    )

            def on_songs_deep(completed: int, total: int, requests: int) -> None:
                if _should_report(completed, total, 50):
                    typer.echo(
                        f"Прямой поиск в Apple Music для оставшихся: {completed}/{total} треков "
                        f"(новых запросов: {requests})"
                    )

            output, checklist, counts = run_thorough_transfer(
                source,
                snapshot_bytes,
                credentials,
                data_dir,
                on_songs_discovery,
                lambda completed, total, counts: typer.echo(
                    f"Первый проход: {completed}/{total}; подтверждено {counts['added']}; "
                    f"спорных/без совпадения {counts['ambiguous'] + counts['unresolved']}"
                ),
                lambda completed, total: typer.echo(
                    f"Базовый поиск в iTunes: {completed}/{total} треков"
                ),
                on_songs_verification,
                allow_alternates=allow_alternates,
                deep_search=deep_search,
                deep_progress=on_songs_deep,
                preferences=preferences,
            )
            typer.echo(
                f"Расширенный проход завершён. Запросов iTunes: {counts['itunes_requests']}; "
                f"новых ID Apple проверено: {counts['catalog_ids_to_check']}; "
                f"глубоких запросов Apple: {counts['deep_requests']}; "
                f"безопасных ID отправлено: {counts['safe_matches_submitted']}."
            )
            typer.echo(f"Остаток: {output.resolve()}")
            typer.echo(f"Список для ручной проверки: {checklist.resolve()}")
            return

        def progress(completed: int, total: int, counts) -> None:
            typer.echo(
                f"Обработано {completed}/{total}; подтверждено: {counts['added']}; "
                f"принято Apple, ожидает проверки: {counts['submitted']}; "
                f"без совпадения/с ошибкой: {counts['unresolved'] + counts['ambiguous'] + counts['search_error'] + counts['lookup_error'] + counts['uncertain']}"
            )

        output, counts, verification_error = run_transfer(
            source,
            snapshot_bytes,
            credentials,
            data_dir,
            limit,
            progress,
            lambda completed, total: typer.echo(f"Поиск совпадений: {completed}/{total}"),
            preferences=preferences,
        )
        typer.echo(f"Подтверждено в Apple Music: {counts['added']}.")
        typer.echo(f"Не добавлено или не подтверждено: {output.resolve()}")
        if verification_error:
            typer.echo(f"Проверка библиотеки не завершилась: {verification_error}", err=True)
    except (TransferError, OSError, ValueError) as error:
        typer.echo(str(error), err=True)
        typer.echo("Повторите ту же команду: сохранённый прогресс будет использован.", err=True)
        raise typer.Exit(1) from None


@app.command()
def retry_missing(
    missed: Annotated[Path, typer.Option(help="CSV из предыдущего переноса.")],
    snapshot: Annotated[
        Path | None, typer.Option(help="JSON-снимок Яндекса; по умолчанию последний.")
    ] = None,
    limit: Annotated[
        int | None, typer.Option(min=1, help="Проверить только первые N выбранных треков.")
    ] = None,
    only_ambiguous: Annotated[
        bool, typer.Option(help="Проверить только спорные треки; отчёт сохранится отдельно.")
    ] = False,
) -> None:
    """Повторно поискать пропущенные песни без добавления в Apple Music."""
    try:
        settings = Settings.load()
        data_dir = settings.data_dir
        if snapshot is None:
            snapshots = list(data_dir.glob("yandex-*.json"))
            if not snapshots:
                raise TransferError("Снимок Яндекса не найден; выполните export-yandex.")
            snapshot = max(snapshots, key=lambda path: path.stat().st_mtime)
        source = load_snapshot(snapshot)
        credentials = load_credentials()
        if not credentials:
            raise TransferError("Сначала выполните auth-apple в интерактивном PowerShell.")
        prefix = "ambiguous-candidates" if only_ambiguous else "recovery-candidates"
        output = data_dir / f"{prefix}-{missed.stem.removeprefix('not-added-')}.csv"

        def progress(completed, total, counts) -> None:
            typer.echo(
                f"Повторно проверено {completed}/{total}; уверенных: {counts['found']}; "
                f"спорных: {counts['ambiguous']}; без совпадения: {counts['unresolved']}"
            )

        output, counts = run_recovery(
            source,
            missed,
            credentials,
            data_dir / "search-cache.sqlite",
            output,
            limit,
            progress,
            status="ambiguous" if only_ambiguous else "unresolved",
            preferences=_match_preferences(settings, None, None),
        )
        typer.echo(f"Кандидаты: {output.resolve()}")
        typer.echo(f"Итог: {dict(counts)}. Библиотека Apple Music не изменена.")
    except (TransferError, OSError, ValueError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None


@app.command()
def apply_recovery_matches(
    recovery: Annotated[Path, typer.Option(help="Полный CSV команды retry-missing, включая --only-ambiguous.")],
    snapshot: Annotated[
        Path | None, typer.Option(help="JSON-снимок Яндекса; по умолчанию последний.")
    ] = None,
    execute: Annotated[
        bool, typer.Option(help="Добавить проверенные совпадения; без флага только показать план.")
    ] = False,
    limit: Annotated[
        int | None, typer.Option(min=1, help="При записи ограничить число разных ID Apple.")
    ] = None,
    recheck_all: Annotated[
        bool, typer.Option(help="Заново оценить все текущие пропуски из отчёта по новым правилам.")
    ] = False,
    prefer_explicit: Annotated[
        bool | None,
        typer.Option("--prefer-explicit/--no-prefer-explicit", help="Предпочитать версию Explicit (E)."),
    ] = None,
    prefer_deluxe: Annotated[
        bool | None,
        typer.Option("--prefer-deluxe/--no-prefer-deluxe", help="Предпочитать Deluxe-альбом."),
    ] = None,
) -> None:
    """Проверить повторный поиск и добавить только безопасные совпадения."""
    try:
        settings = Settings.load()
        data_dir = settings.data_dir
        if snapshot is None:
            snapshots = list(data_dir.glob("yandex-*.json"))
            if not snapshots:
                raise TransferError("Снимок Яндекса не найден; выполните export-yandex.")
            snapshot = max(snapshots, key=lambda path: path.stat().st_mtime)
        snapshot_bytes = snapshot.read_bytes()
        source = load_snapshot(snapshot)
        credentials = load_credentials()
        if not credentials:
            raise TransferError("Сначала выполните auth-apple в интерактивном PowerShell.")

        def progress(completed, total, counts) -> None:
            typer.echo(
                f"Отправлено ID Apple: {completed}/{total}; "
                f"подтверждено в библиотеке: {counts['added']}; "
                f"ожидает подтверждения: {counts['submitted']}"
            )

        counts, verification_error = apply_recovery(
            source,
            snapshot_bytes,
            recovery,
            credentials,
            data_dir,
            execute=execute,
            limit=limit,
            recheck_all=recheck_all,
            preferences=_match_preferences(settings, prefer_explicit, prefer_deluxe),
            progress=progress if execute else None,
        )
        typer.echo(
            f"Повторный поиск: можно отправить {counts['ready_to_submit']} исходных треков "
            f"({counts['unique_ids_to_submit']} разных ID Apple); "
            f"уже в библиотеке: {counts['already_in_library']}; "
            f"спорных/без совпадения: {counts['not_found_or_ambiguous']}; "
            f"строгую проверку не прошли: "
            f"{counts['needs_review'] + counts['changed_or_invalid_match']}."
        )
        if execute:
            typer.echo(
                f"Отправлено разных ID: {counts['actually_submitted_ids']}; "
                f"всего подтверждено в библиотеке: {counts['confirmed_total']}; "
                f"ожидает подтверждения: {counts['submitted_total']}."
            )
            if verification_error:
                typer.echo(f"Проверка библиотеки не завершилась: {verification_error}", err=True)
        else:
            typer.echo("Это предварительный просмотр: библиотека и журнал не изменены.")
    except (TransferError, OSError, ValueError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None


@app.command("apply-manual-review")
def apply_manual_review_cmd(
    checklist: Annotated[Path, typer.Option(help="CSV manual-checklist-thorough с выбранными ссылками в manual_result.")],
    snapshot: Annotated[Path, typer.Option(help="JSON-снимок Яндекса для этого переноса.")],
    execute: Annotated[
        bool, typer.Option(help="Добавить выбранные песни; без флага только показать план.")
    ] = False,
) -> None:
    """Применить вручную выбранные песни Apple Music из проверочного CSV."""
    try:
        credentials = load_credentials()
        if not credentials:
            raise TransferError("Сначала выполните auth-apple в интерактивном PowerShell.")
        counts, verification_error = apply_manual_review(
            load_snapshot(snapshot), snapshot.read_bytes(), checklist, credentials,
            Settings().data_dir, execute=execute,
        )
        typer.echo(
            f"Выбрано: {counts['selected']}; уже обработано: {counts['already_handled']}; "
            f"уже в библиотеке: {counts['already_in_library']}; "
            f"готово к отправке: {counts['ready_to_submit']} исходных треков "
            f"({counts['unique_ids_to_submit']} разных ID Apple)."
        )
        if execute:
            typer.echo(
                f"Отправлено ID Apple: {counts['submitted_ids']}; "
                f"подтверждено всего: {counts['confirmed_total']}; "
                f"ожидает подтверждения: {counts['submitted_total']}."
            )
            if verification_error:
                typer.echo(f"Проверка библиотеки не завершилась: {verification_error}", err=True)
        else:
            typer.echo("Это предварительный просмотр: библиотека и журнал не изменены.")
    except (TransferError, OSError, ValueError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None


@app.command()
def review_ambiguous(
    candidates: Annotated[Path, typer.Option(help="CSV команды retry-missing --only-ambiguous.")],
    snapshot: Annotated[Path, typer.Option(help="JSON-снимок Яндекса для этого переноса.")],
    storefront: Annotated[str, typer.Option(help="Регион каталога Apple, например kg.")] = "kg",
) -> None:
    """Составить офлайн-таблицу спорных записей с тремя вариантами Apple."""
    try:
        data_dir = Settings().data_dir
        output = data_dir / f"ambiguous-review-{candidates.stem.removeprefix('ambiguous-candidates-')}.csv"
        counts = build_review(
            load_snapshot(snapshot), candidates, data_dir / "search-cache.sqlite", output,
            storefront=storefront,
        )
        typer.echo(
            f"Для ручной проверки: {counts['needs_review']}; "
            f"прошли строгую проверку: {counts['automatic']}. Файл: {output.resolve()}"
        )
        typer.echo("Библиотека Apple Music и журнал переноса не изменены.")
    except (TransferError, OSError, ValueError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None


@app.command()
def manual_checklist(
    snapshot: Annotated[Path, typer.Option(help="JSON-снимок Яндекса для переноса.")],
    missed: Annotated[Path, typer.Option(help="Текущий CSV not-added после добавления.")],
    ambiguous: Annotated[Path, typer.Option(help="CSV повторного поиска спорных.")],
    recovery: Annotated[Path, typer.Option(help="CSV повторного поиска ненайденных.")],
    output: Annotated[
        Path | None, typer.Option(help="Новый CSV; существующий файл не перезаписывается.")
    ] = None,
) -> None:
    """Сохранить отдельный список песен для ручного поиска в Apple Music."""
    try:
        if output is None:
            output = Settings().data_dir / f"manual-checklist-{missed.stem.removeprefix('not-added-')}.csv"
        counts = build_manual_checklist(
            load_snapshot(snapshot), missed, ambiguous, recovery, output,
            cache_path=Settings().data_dir / "search-cache.sqlite",
        )
        typer.echo(
            f"Ручной поиск: спорных {counts['ambiguous']}, без совпадения "
            f"{counts['unresolved']}; всего {sum(counts.values())}. Файл: {output.resolve()}"
        )
        typer.echo("Ожидающие подтверждения и уже добавленные песни в список не включены.")
    except (TransferError, OSError, ValueError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
