import http.client
import json
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from unittest.mock import Mock

from app.media import after_success, cleanup, mark_upload, receipt
from app.server import Application, Handler, Server
from app.storage import digest


class MediaTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.app = Application(self.root / "synthetic")
        self.store = self.app.store
        self.original = self.root / "sample.mp4"
        self.original.write_bytes(b"A"*100000)

    def job(self, n=1, marked=True):
        path = self.store.inbox / (f"{n:010x}_" + self.original.name)
        path.write_bytes(self.original.read_bytes())
        sha = digest(path)
        if marked:
            mark_upload(self.store, path, sha)
        key = self.store.create(path, "auto")
        self.store.initialize_transcript(key, [{"start":0, "end":1, "text":"Test"}], 1,
            source_sha256_before=sha, source_sha256_after=sha,
            source_unchanged=True, source_mtime_unchanged=True)
        audio = self.store.project(key) / "work" / "audio.wav"
        with wave.open(str(audio), "wb") as stream:
            stream.setparams((1,2,16000,0,"NONE",""))
            stream.writeframes(bytes(32000))
        return key, path, audio

    def test_repeated_full_runs_and_validated_audio(self):
        for n in range(8):
            key, path, audio = self.job(n)
            self.app.process = Mock()
            self.app.process.wait.return_value = 0
            self.app.finish_upload(self.app.process, path, key)
            self.assertFalse(path.exists())
            self.assertTrue(audio.exists())
            with self.assertRaises((ValueError, FileNotFoundError)):
                cleanup(self.store, {"project":key}, False)
            self.store.validate(key, 0, lambda *_: b"%PDF-1.4\n%%EOF")
            plan = cleanup(self.store, {"project":key}, False)
            self.assertEqual(plan["bytes"], 32044)
            cleanup(self.store, dict(plan, project=key, confirmed=True), True)
            self.assertFalse(audio.exists())
            self.assertTrue(self.store.working(key)["segments"])
            self.assertTrue((self.store.project(key) / "exports/transcription_v1.pdf").exists())
        self.assertEqual(list(self.store.inbox.iterdir()), [])
        self.assertEqual(self.original.read_bytes(), b"A"*100000)

    def test_legacy_requires_original_confirmation_and_fresh_preview(self):
        key, path, audio = self.job(marked=False)
        after_success(self.store, path, key)
        payload = {"name":path.name, "original":str(self.original)}
        plan = cleanup(self.store, payload, False)
        with self.assertRaises(ValueError):
            cleanup(self.store, dict(payload, **plan), True)
        self.original.write_bytes(b"B"*100000)
        with self.assertRaises(ValueError):
            cleanup(self.store, dict(payload, **plan, confirmed=True), True)
        self.assertTrue(path.exists())
        self.original.write_bytes(b"A"*100000)
        plan = cleanup(self.store, payload, False)
        cleanup(self.store, dict(payload, **plan, confirmed=True), True)
        self.assertFalse(path.exists())
        self.assertTrue(self.original.exists() and audio.exists())

    def test_failed_cancelled_interrupted_retry_and_shared(self):
        key, path, audio = self.job()
        self.app.process = Mock()
        self.app.process.wait.return_value = -1
        self.app.finish_upload(self.app.process, path, key)
        self.assertTrue(path.exists())
        for status in ("ERROR","QUEUED","TRANSCRIBING","CANCELLED"):
            self.store.metadata(key, status=status)
            with self.assertRaises(ValueError):
                after_success(self.store, path, key)
        self.store.metadata(key, status="TRANSCRIBING")
        restarted = Application(self.store.root)
        self.assertEqual(restarted.store.metadata(key)["error_code"], "INTERRUPTED")
        retry = self.store.create(path, "auto")
        with self.assertRaises(ValueError):
            after_success(self.store, path, retry)
        self.assertTrue(audio.exists() and path.exists())

    def test_short_test_and_changed_file_never_removed(self):
        key, path, audio = self.job()
        self.store.metadata(key, test=True, limit_seconds=300)
        with self.assertRaises(ValueError):
            after_success(self.store, path, key)
        self.store.metadata(key, test=False, limit_seconds=None)
        path.write_bytes(b"B"*100000)
        with self.assertRaises(ValueError):
            after_success(self.store, path, key)
        self.assertTrue(path.exists() and audio.exists())

    def test_preview_stale_after_validation_and_audio_first_release(self):
        key, path, audio = self.job(marked=False)
        payload = {"name":path.name, "original":str(self.original)}
        first = cleanup(self.store, payload, False)
        self.store.validate(key, 0, lambda *_: b"%PDF-1.4\n%%EOF")
        with self.assertRaises(ValueError):
            cleanup(self.store, dict(payload, **first, confirmed=True), True)
        plan = cleanup(self.store, {"project":key}, False)
        cleanup(self.store, dict(plan, project=key, confirmed=True), True)
        self.assertTrue(path.exists() and not audio.exists())
        plan = cleanup(self.store, payload, False)
        cleanup(self.store, dict(payload, **plan, confirmed=True), True)
        self.assertTrue(self.original.exists() and not path.exists())

    def test_unrelated_original_and_invalid_transcript(self):
        key, path, audio = self.job()
        after_success(self.store, self.original, key)
        self.assertTrue(self.original.exists() and path.exists())
        (self.store.project(key) / "raw_transcript.json").write_bytes(b"{}")
        self.app.process = Mock()
        self.app.process.wait.return_value = 0
        self.app.finish_upload(self.app.process, path, key)
        self.assertTrue(path.exists() and audio.exists())

    def test_http_upload_receipt_and_scoped_legacy_release(self):
        server = Server(("127.0.0.1", 0), Handler)
        server.app = self.app
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def post(url, payload, authorized=True):
            client = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                headers = {"Content-Type":"application/json"}
                if authorized:
                    headers["X-LocalASR-Token"] = self.app.token
                client.request("POST", "/api/" + url, body, headers)
                response = client.getresponse()
                return response.status, json.loads(response.read())
            finally:
                client.close()

        code, uploaded = post("upload?name=sample.mp4", self.original.read_bytes())
        self.assertEqual(code, 200)
        new = self.store.inbox / uploaded["name"]
        self.assertTrue(receipt(self.store, new).exists())
        key, path, audio = self.job(marked=False)
        payload = {"name":path.name, "original":str(self.original)}
        self.assertEqual(post("media-preview", payload, False)[0], 403)
        self.app.process = Mock()
        self.app.process.poll.return_value = None
        self.assertEqual(post("media-preview", payload)[0], 409)
        self.app.process = None
        code, plan = post("media-preview", payload)
        self.assertEqual(code, 200)
        self.assertEqual(plan["bytes"], 100000)
        self.assertEqual(post("release-media", dict(payload, **plan))[0], 409)
        self.assertTrue(path.exists())
        self.assertEqual(post("release-media", dict(payload, **plan, confirmed=True))[0], 200)
        self.assertFalse(path.exists())
        self.assertTrue(audio.exists() and new.exists() and self.original.exists())
