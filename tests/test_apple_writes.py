import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from playwright.async_api import Error as PlaywrightError

from music_transfer.errors import TransferError
from music_transfer.providers.apple import itunes
from music_transfer.providers.apple.web import (
    AppleWebCredentials,
    _launch_browser_context,
    add_songs_to_library,
    library_catalog_ids,
    lookup_songs,
    search_songs,
)


class AppleWriteTests(unittest.TestCase):
    def test_add_uses_catalog_ids_and_requires_accepted_response(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(202)

        original_client = httpx.Client
        credentials = AppleWebCredentials("Bearer example", "user example")
        with patch(
            "music_transfer.providers.apple.web.httpx.Client",
            side_effect=lambda **kwargs: original_client(
                transport=httpx.MockTransport(respond), **kwargs
            ),
        ):
            add_songs_to_library(credentials, ["101", "102"])
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].method, "POST")
        self.assertEqual(requests[0].url.path, "/v1/me/library")
        self.assertEqual(requests[0].url.params["ids[songs]"], "101,102")

        def reject(request):
            return httpx.Response(500, request=request)

        with patch(
            "music_transfer.providers.apple.web.httpx.Client",
            side_effect=lambda **kwargs: original_client(
                transport=httpx.MockTransport(reject), **kwargs
            ),
        ), self.assertRaisesRegex(TransferError, "HTTP 500"):
            add_songs_to_library(credentials, ["101"])

    def test_library_confirmation_reads_every_page(self):
        seen = []

        def respond(request):
            seen.append(request.url.path)
            if request.url.params.get("offset"):
                return httpx.Response(
                    200,
                    json={"data": [{"attributes": {"playParams": {"catalogId": "102"}}}]},
                )
            return httpx.Response(
                200,
                json={
                    "data": [{"attributes": {"playParams": {"catalogId": "101"}}}],
                    "next": "/v1/me/library/songs?limit=100&offset=100",
                },
            )

        original_client = httpx.Client
        with patch(
            "music_transfer.providers.apple.web.httpx.Client",
            side_effect=lambda **kwargs: original_client(
                transport=httpx.MockTransport(respond), **kwargs
            ),
        ):
            result = library_catalog_ids(AppleWebCredentials("Bearer example", "user example"))
        self.assertEqual(result, {"101", "102"})
        self.assertEqual(len(seen), 2)

    def test_apple_and_itunes_preserve_content_rating(self):
        def respond(request):
            if request.url.path.endswith("/search"):
                return httpx.Response(200, json={
                    "results": {"songs": {"data": [{
                        "id": "10",
                        "attributes": {
                            "name": "Song", "artistName": "Artist",
                            "albumName": "Album", "durationInMillis": 180_000,
                            "contentRating": "explicit",
                        },
                    }]}}
                })
            return httpx.Response(200, json={
                "data": [{
                    "id": "11",
                    "attributes": {
                        "name": "Song", "artistName": "Artist",
                        "albumName": "Album", "durationInMillis": 180_000,
                        "contentRating": "clean",
                    },
                }]
            })

        original_client = httpx.Client
        creds = AppleWebCredentials("Bearer example", "user example")
        with patch(
            "music_transfer.providers.apple.web.httpx.Client",
            side_effect=lambda **kwargs: original_client(
                transport=httpx.MockTransport(respond), **kwargs
            ),
        ):
            searched = search_songs(creds, "kg", "Artist Song")
            looked_up = lookup_songs(creds, "kg", ["11"])
        self.assertEqual(searched[0]["content_rating"], "explicit")
        self.assertEqual(looked_up[0]["content_rating"], "clean")

        itunes_client = httpx.Client(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"results": [
                {"kind": "song", "trackId": 1, "trackName": "A", "artistName": "X",
                 "trackExplicitness": "explicit"},
                {"kind": "song", "trackId": 2, "trackName": "B", "artistName": "X",
                 "trackExplicitness": "cleaned"},
                {"kind": "song", "trackId": 3, "trackName": "C", "artistName": "X",
                 "trackExplicitness": "notExplicit"},
            ]})
        ))
        with itunes_client:
            items = itunes.search_songs(itunes_client, "KG", "X")
        self.assertEqual([item["content_rating"] for item in items], ["explicit", "clean", None])

    def test_launch_browser_context_prefers_chrome_without_fallback(self):
        chrome_context = object()
        launch = AsyncMock(return_value=chrome_context)
        playwright = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch))
        profile_dir = Path("data/apple-browser-profile")

        result = asyncio.run(_launch_browser_context(playwright, profile_dir))

        self.assertIs(result, chrome_context)
        launch.assert_awaited_once_with(str(profile_dir), channel="chrome", headless=False)

    def test_launch_browser_context_falls_back_to_chromium(self):
        chromium_context = object()
        launch = AsyncMock(side_effect=[PlaywrightError("no chrome"), chromium_context])
        playwright = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch))
        profile_dir = Path("data/apple-browser-profile")

        result = asyncio.run(_launch_browser_context(playwright, profile_dir))

        self.assertIs(result, chromium_context)
        self.assertEqual(launch.await_count, 2)
        self.assertEqual(
            launch.await_args_list[0].kwargs, {"channel": "chrome", "headless": False}
        )
        self.assertEqual(launch.await_args_list[1].kwargs, {"headless": False})

    def test_launch_browser_context_raises_when_both_fail(self):
        launch = AsyncMock(
            side_effect=[PlaywrightError("no chrome"), PlaywrightError("no chromium")]
        )
        playwright = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch))
        profile_dir = Path("data/apple-browser-profile")

        with self.assertRaisesRegex(TransferError, "Google Chrome или Chromium"):
            asyncio.run(_launch_browser_context(playwright, profile_dir))
        self.assertEqual(launch.await_count, 2)

    def test_macos_start_script_uses_lf_line_endings(self):
        script_path = Path(__file__).resolve().parent.parent / "start-transfer.sh"
        self.assertTrue(script_path.is_file())
        raw = script_path.read_bytes()
        self.assertTrue(raw.startswith(b"#!/usr/bin/env bash\n"))
        self.assertNotIn(b"\r", raw)


if __name__ == "__main__":
    unittest.main()
