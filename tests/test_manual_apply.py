import csv
from unittest.mock import patch

import pytest

from music_transfer.errors import TransferError
from music_transfer.models import Artist, ResourceRef, Snapshot, Track
from music_transfer.pipeline.importing import TransferJournal, transfer_run_id
from music_transfer.pipeline.manual_apply import apply_manual_review, song_id
from music_transfer.providers.apple.web import AppleProbe, AppleWebCredentials


def test_song_id_accepts_apple_song_links_only():
    assert song_id("https://music.apple.com/kg/album/rabiosa/888878323?i=888878526") == (
        "888878526"
    )
    assert song_id("https://music.apple.com/kg/song/rabiosa/888878526") == "888878526"
    assert song_id("888878526") == "888878526"
    assert song_id("skip") is None
    with pytest.raises(TransferError):
        song_id("https://music.apple.com/kg/album/rabiosa/888878323")
    with pytest.raises(TransferError):
        song_id("https://example.com/kg/song/rabiosa/888878526")


def test_manual_choice_previews_then_adds_once(tmp_path):
    snapshot = Snapshot(source="yandex", liked_tracks=[Track(
        ref=ResourceRef(provider="yandex", kind="track", id="1"),
        title="Rabiosa", artists=[Artist(name="Shakira")],
    )])
    credentials = AppleWebCredentials("Bearer example", "user example")
    snapshot_bytes = b"snapshot"
    run_id = transfer_run_id(snapshot_bytes, "kg", credentials)
    checklist = tmp_path / f"manual-checklist-thorough-{run_id}-1.csv"
    with checklist.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=["yandex_id", "manual_result"])
        writer.writeheader()
        writer.writerow({
            "yandex_id": "1",
            "manual_result": "https://music.apple.com/kg/album/rabiosa/888878323?i=888878526",
        })
    journal = TransferJournal(tmp_path / "transfer.sqlite", run_id)
    journal.set("1", "ambiguous", None, "review")
    journal.close()
    catalog_song = {"id": "888878526", "title": "Rabiosa", "artist": "Shakira"}
    with (
        patch("music_transfer.pipeline.manual_apply.web.probe",
              return_value=AppleProbe("kg")),
        patch("music_transfer.pipeline.manual_apply.web.lookup_songs",
              return_value=[catalog_song]),
        patch("music_transfer.pipeline.manual_apply.web.library_catalog_ids",
              side_effect=[set(), set(), {"888878526"}]),
        patch("music_transfer.pipeline.manual_apply.web.add_songs_to_library") as add,
    ):
        preview, _ = apply_manual_review(
            snapshot, snapshot_bytes, checklist, credentials, tmp_path
        )
        assert preview["ready_to_submit"] == 1
        add.assert_not_called()
        result, error = apply_manual_review(
            snapshot, snapshot_bytes, checklist, credentials, tmp_path, execute=True
        )
    assert error is None
    assert result["submitted_ids"] == 1
    assert result["confirmed_total"] == 1
    add.assert_called_once_with(credentials, ["888878526"])
    journal = TransferJournal(tmp_path / "transfer.sqlite", run_id)
    try:
        assert journal.get("1")[0] == "added"
    finally:
        journal.close()
