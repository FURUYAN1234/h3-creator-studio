import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx
from fastapi.testclient import TestClient

from studio import main, muse


class MusePayloadTest(unittest.TestCase):
    def test_payload_rounds_duration_and_keeps_reference_data_local(self):
        with tempfile.TemporaryDirectory() as td:
            image = Path(td) / "ref.png"
            image.write_bytes(b"png")
            payload = muse.build_payload("girl sings", 5.1, "16:9", reference_images=[image])
        self.assertEqual(payload["model"], muse.MODEL)
        self.assertEqual(payload["duration"], 6)
        self.assertEqual(payload["ratio"], "16:9")
        self.assertTrue(payload["reference_images"][0]["image_url"].startswith("data:image/png;base64,"))

    def test_unsupported_ratio_is_rejected(self):
        with self.assertRaises(muse.MuseError):
            muse.build_payload("x", 5, "4:5")

    def test_local_draft_is_a_video_reference(self):
        with tempfile.TemporaryDirectory() as td:
            draft = Path(td) / "draft.mp4"
            draft.write_bytes(b"mp4")
            payload = muse.build_payload("edit", 5, "16:9", reference_videos=[draft], previous_video=draft)
        self.assertEqual(payload["ratio"], "16:9")
        self.assertTrue(payload["reference_videos"][0]["video_url"].startswith("data:video/mp4;base64,"))
        self.assertEqual(payload["previous_video"]["video_url"], payload["reference_videos"][0]["video_url"])


class MuseClientTest(unittest.TestCase):
    def test_create_poll_and_download_use_bearer_without_logging_key(self):
        seen = []

        def handler(request):
            seen.append((request.method, request.url.path, request.headers.get("authorization")))
            if request.method == "POST":
                return httpx.Response(200, json={"id": "vid-1", "status": "queued"})
            if request.url.path.endswith("/content"):
                return httpx.Response(200, content=b"mp4")
            return httpx.Response(200, json={"id": "vid-1", "status": "completed"})

        async def run():
            transport = httpx.MockTransport(handler)
            async with httpx.AsyncClient(transport=transport) as client:
                api = muse.MuseClient("secret-key", base_url="https://meta.test", client=client)
                with tempfile.TemporaryDirectory() as td:
                    dest = Path(td) / "video.mp4"
                    result = await api.create_and_download({"model": muse.MODEL}, dest)
                    self.assertEqual(result["id"], "vid-1")
                    self.assertEqual(dest.read_bytes(), b"mp4")

        asyncio.run(run())
        self.assertEqual(seen, [("POST", "/v1/videos", "Bearer secret-key"),
                                ("GET", "/v1/videos/vid-1", "Bearer secret-key"),
                                ("GET", "/v1/videos/vid-1/content", "Bearer secret-key")])


class CredentialStoreTest(unittest.TestCase):
    def test_store_reports_only_configured(self):
        store = muse.MuseCredentialStore()
        self.assertFalse(store.configured)
        store.set("secret-key")
        self.assertTrue(store.configured)
        store.clear()
        self.assertFalse(store.configured)


class MuseSmokeApiTest(unittest.TestCase):
    def test_smoke_uses_registered_memory_key_and_returns_local_video(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            previous_output_dir = main.OUTPUTS_DIR
            previous_store = getattr(main.app.state, "muse", None)
            main.OUTPUTS_DIR = root
            main.app.state.muse = muse.MuseCredentialStore()
            main.app.state.muse.set("secret-key")

            async def fake_create_and_download(self, payload, dest):
                assert payload["model"] == muse.MODEL
                assert payload["duration"] == 4
                assert payload["ratio"] == "16:9"
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"mp4")
                return {"id": "vid-1", "status": "completed"}

            try:
                with mock.patch.object(muse.MuseClient, "create_and_download", new=fake_create_and_download):
                    response = TestClient(main.app).post("/api/muse/smoke", json={"prompt": "test", "duration_s": 4})
                self.assertEqual(response.status_code, 200, response.text)
                result = response.json()
                self.assertEqual(result["provider"], "muse")
                self.assertEqual(result["video_id"], "vid-1")
                self.assertTrue((root / "muse-smoke").glob("*.mp4"))
                self.assertNotIn("secret-key", response.text)
            finally:
                main.OUTPUTS_DIR = previous_output_dir
                main.app.state.muse = previous_store
