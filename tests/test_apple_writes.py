import unittest
from unittest.mock import patch

import httpx

from music_transfer.errors import TransferError
from music_transfer.providers.apple.web import (
    AppleWebCredentials,
    add_songs_to_library,
    library_catalog_ids,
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


if __name__ == "__main__":
    unittest.main()
