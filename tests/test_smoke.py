import json
import unittest
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from youtube_transcript_api import RequestBlocked

import exoplanet

FEED_URL = "https://example.invalid/sample.rss"
FIXTURE = Path(__file__).parent / "fixtures" / "sample.rss"


class SampleFeedSmokeTest(unittest.TestCase):
    def test_curate_sample_feed(self):
        def serve_feed(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(str(request.url), FEED_URL)
            return httpx.Response(200, content=FIXTURE.read_bytes())

        with TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "exoplanet.toml"
            config.write_text(
                f'feeds = ["{FEED_URL}"]\n'
                'model_id = "fake-model"\n'
                "max_chars_per_item = 1000\n"
                "min_score = 7\n"
                "rejected_page_limit = 10\n",
                encoding="utf-8",
            )
            taste = root / "taste_profile.md"
            taste.write_text("Sample taste profile", encoding="utf-8")
            seen = root / "state" / "seen.json"
            rejected_log = root / "state" / "rejected.jsonl"
            content = root / "content"
            rejected_page = content / "pages" / "rejected.md"

            client_factory = partial(
                httpx.Client, transport=httpx.MockTransport(serve_feed), trust_env=False
            )
            with (
                patch(
                    "socket.getaddrinfo",
                    side_effect=AssertionError("Unexpected DNS lookup"),
                ),
                patch(
                    "socket.socket.connect",
                    side_effect=AssertionError("Unexpected connection"),
                ),
                patch.multiple(
                    exoplanet,
                    CONFIG_PATH=config,
                    TASTE_PATH=taste,
                    SEEN_PATH=seen,
                    REJECTED_LOG=rejected_log,
                    EXOPLANET_DIR=content,
                    REJECTED_PAGE=rejected_page,
                ),
                patch.object(exoplanet, "datetime", wraps=datetime) as clock,
                patch.object(exoplanet.httpx, "Client", new=client_factory),
                patch.object(
                    exoplanet.YouTubeTranscriptApi, "fetch", autospec=True
                ) as fetch,
                patch.object(
                    exoplanet, "load_model", return_value=(None, None)
                ) as load,
                patch.object(exoplanet, "evaluate_with_llm", autospec=True) as evaluate,
            ):
                clock.now.return_value = datetime(2026, 1, 2, tzinfo=timezone.utc)
                fetch.side_effect = [
                    [
                        SimpleNamespace(text="Sample captions."),
                        SimpleNamespace(text="Second line."),
                    ],
                    RequestBlocked("caption0002"),
                ]
                evaluate.side_effect = [
                    {
                        "score": 9,
                        "tags": ["sample"],
                        "tldr": "A deterministic summary.",
                        "reason": "Sample match.",
                    },
                    {"score": 2, "reason": "Sample rejection."},
                ]

                exoplanet.main()

            self.assertEqual(
                [call.args[1] for call in fetch.call_args_list],
                ["caption0001", "caption0002"],
            )
            load.assert_called_once_with("fake-model")
            self.assertEqual(
                [call.args[3:] for call in evaluate.call_args_list],
                [
                    (
                        "YouTube",
                        "Title: Sample with captions\nFeed Categories: Science\n\n"
                        "Transcript:\nSample captions. Second line.",
                    ),
                    (
                        "YouTube (No Transcript)",
                        "Title: Sample without captions\n\nDescription:\n"
                        "Metadata is available even when captions are blocked.",
                    ),
                ],
            )
            articles = list(content.glob("*.md"))
            self.assertEqual(len(articles), 1)
            article_text = articles[0].read_text(encoding="utf-8")
            self.assertIn("Title: Sample with captions\n", article_text)
            self.assertIn("Date: 2026-01-01 10:00 +0000\n", article_text)
            self.assertIn("Category: Exoplanet Sample Feed", article_text)
            self.assertIn("A deterministic summary.", article_text)
            rejected = json.loads(rejected_log.read_text(encoding="utf-8"))
            self.assertEqual(rejected["title"], "Sample without captions")
            self.assertEqual(rejected["score"], 2)
            self.assertIn(
                "Sample rejection.", rejected_page.read_text(encoding="utf-8")
            )
            self.assertEqual(
                {
                    item["title"]: item["score"]
                    for item in json.loads(seen.read_text(encoding="utf-8")).values()
                },
                {"Sample with captions": 9, "Sample without captions": 2},
            )
