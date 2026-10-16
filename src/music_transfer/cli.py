import asyncio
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
from music_transfer.pipeline.pilot import (
    run_pilot,
    save_report,
    save_report_markdown,
    select_playlist,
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


@app.command()
def match_playlist(
    snapshot: Annotated[
        Path | None, typer.Option(help="JSON-снимок Яндекса; по умолчанию последний.")
    ] = None,
    playlist_id: Annotated[
        str | None, typer.Option(help="ID плейлиста; по умолчанию короткий собственный.")
    ] = None,
    limit: Annotated[int, typer.Option(min=1, max=100, help="Число первых позиций.")] = 10,
) -> None:
    """Проверить совпадения без изменения медиатеки Apple Music."""
    try:
        data_dir = Settings().data_dir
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
        report = run_pilot(source, playlist, credentials, data_dir / "search-cache.sqlite", limit)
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
        data_dir = Settings().data_dir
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
) -> None:
    """Перенести любимые песни; пропуски и ошибки записать в CSV."""
    try:
        data_dir = Settings().data_dir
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
        typer.echo(f"Перенос любимых песен: {len(source.liked_tracks)} в снимке.")

        if thorough:
            output, checklist, counts = run_thorough_transfer(
                source,
                snapshot_bytes,
                credentials,
                data_dir,
                lambda completed, total, requests: typer.echo(
                    f"Расширенный поиск: {completed}/{total}; новых запросов iTunes: {requests}"
                ),
                lambda completed, total, counts: typer.echo(
                    f"Первый проход: {completed}/{total}; подтверждено {counts['added']}; "
                    f"спорных/без совпадения {counts['ambiguous'] + counts['unresolved']}"
                ),
                lambda completed, total: typer.echo(
                    f"Первичный поиск: {completed}/{total}"
                ),
                lambda completed, total, available: typer.echo(
                    f"Проверка каталога: {completed}/{total}; доступны {available}"
                ),
                allow_alternates=allow_alternates,
                deep_search=deep_search,
                deep_progress=lambda completed, total, requests: typer.echo(
                    f"Глубокий поиск Apple: {completed}/{total}; новых запросов: {requests}"
                ),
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
        data_dir = Settings().data_dir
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
) -> None:
    """Проверить повторный поиск и добавить только безопасные совпадения."""
    try:
        data_dir = Settings().data_dir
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
