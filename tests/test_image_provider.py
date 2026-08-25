#!/usr/bin/env python3
"""Focused tests for the optional Atlas image provider."""

import importlib.util
import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("image_provider", ROOT / "tools" / "image_provider.py")
IMAGE_PROVIDER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(IMAGE_PROVIDER)


class FakeResponse:
    def __init__(self, payload=None, status_code=200, content=b""):
        self.payload = payload
        self.status_code = status_code
        self.content = content

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise IMAGE_PROVIDER.requests.HTTPError(f"HTTP {self.status_code}")


def atlas_args():
    return SimpleNamespace(
        provider="atlas",
        model=None,
        prompt="editorial documentary still",
        size="1024x1024",
        quality="high",
        background=None,
        output_format="png",
        output_compression=None,
        poll_interval=0.01,
        timeout=10,
    )


class AtlasProviderTests(unittest.TestCase):
    @patch.dict(os.environ, {"ATLASCLOUD_API_KEY": "test-key"}, clear=False)
    @patch.object(IMAGE_PROVIDER.time, "sleep")
    @patch.object(IMAGE_PROVIDER.requests, "get")
    @patch.object(IMAGE_PROVIDER.requests, "post")
    def test_generate_posts_once_polls_and_downloads(self, post, get, _sleep):
        post.return_value = FakeResponse({"code": 200, "data": {"id": "pred-1", "status": "starting"}})
        get.side_effect = [
            FakeResponse({"code": 200, "data": {"id": "pred-1", "status": "completed", "outputs": ["https://example.test/image.png"]}}),
            FakeResponse(content=b"png-bytes"),
        ]

        with tempfile.TemporaryDirectory() as tmp, patch.object(IMAGE_PROVIDER.Path, "cwd", return_value=Path(tmp)):
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                IMAGE_PROVIDER.generate(atlas_args())
            result_path = Path(tmp) / "output_images"
            self.assertEqual([path.read_bytes() for path in result_path.iterdir()], [b"png-bytes"])

        self.assertEqual(post.call_count, 1)
        self.assertEqual(get.call_count, 2)
        self.assertIn('"provider": "atlas"', stdout.getvalue())

    @patch.object(IMAGE_PROVIDER.time, "sleep")
    @patch.object(IMAGE_PROVIDER.requests, "get")
    def test_prediction_get_retries_transient_status(self, get, sleep):
        get.side_effect = [
            FakeResponse(status_code=503),
            FakeResponse({"code": 200, "data": {"id": "pred-1", "status": "completed"}}),
        ]
        prediction = IMAGE_PROVIDER.atlas_prediction("test-key", "pred-1")
        self.assertEqual(prediction["status"], "completed")
        self.assertEqual(get.call_count, 2)
        sleep.assert_called_once_with(1)

    @patch.dict(os.environ, {"ATLASCLOUD_API_KEY": "test-key"}, clear=False)
    @patch.object(IMAGE_PROVIDER.requests, "post")
    def test_generation_post_is_not_retried(self, post):
        post.side_effect = IMAGE_PROVIDER.requests.Timeout("timed out")
        with self.assertRaises(SystemExit) as exit_context:
            IMAGE_PROVIDER.generate(atlas_args())
        self.assertEqual(exit_context.exception.code, 1)
        self.assertEqual(post.call_count, 1)


if __name__ == "__main__":
    unittest.main()
