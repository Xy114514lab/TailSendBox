"""Unit tests for TailSendBox core modules and HTTP service."""
from __future__ import annotations

import http.client
import json
import tempfile
import unittest
import urllib.parse
import zipfile
from pathlib import Path
from unittest import mock

import tailsend
from core.config import load_config
from core.db import QueueDB
from core.http_server import (
    HTTPContext,
    TailSendHTTPServer,
    client_allowed,
    content_disposition,
    delete_task_file,
    safe_filename,
)


class TestConfigAndHelpers(unittest.TestCase):
    def test_client_allowed(self):
        self.assertTrue(client_allowed("100.64.0.1"))
        self.assertTrue(client_allowed("100.127.255.254"))
        self.assertTrue(client_allowed("127.0.0.1"))
        self.assertTrue(client_allowed("::1"))
        self.assertTrue(client_allowed("::ffff:100.100.100.100"))
        self.assertFalse(client_allowed("192.168.1.10"))
        self.assertFalse(client_allowed("10.0.0.5"))
        self.assertFalse(client_allowed("8.8.8.8"))
        self.assertFalse(client_allowed("not-an-ip"))

    def test_safe_filename_sanitization(self):
        self.assertEqual(safe_filename("../../etc/passwd"), "passwd")
        self.assertEqual(safe_filename(r"C:\Windows\System32\cmd.exe"), "cmd.exe")
        self.assertEqual(safe_filename(".."), "upload.bin")
        self.assertEqual(safe_filename("a:b*c?d<e>f|g.txt"), "abcdefg.txt")
        self.assertEqual(safe_filename("中文 文件.pdf"), "中文 文件.pdf")

    def test_content_disposition_utf8(self):
        header = content_disposition("测试报告.pdf")
        self.assertIn("filename*=", header)
        self.assertIn(urllib.parse.quote("测试报告.pdf", safe=""), header)

    def test_load_config_mode_compat(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps({"default_mode": "web", "port": 54321}), encoding="utf-8")
            cfg = load_config(cfg_path)
            self.assertEqual(cfg["port"], 54321)
            self.assertEqual(cfg["default_mode"], "web")
            self.assertEqual(cfg["mode"], "web")

    def test_delete_task_file_only_inside_managed_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outbox = root / "outbox"
            external = root / "external"
            outbox.mkdir()
            external.mkdir()
            managed_file = outbox / "a.txt"
            outside_file = external / "b.txt"
            managed_file.write_text("hi", encoding="utf-8")
            outside_file.write_text("keep", encoding="utf-8")
            cfg = {"outbox_dir": str(outbox), "upload_dir": str(root / "upload")}

            self.assertTrue(delete_task_file({"file_path": str(managed_file)}, cfg))
            self.assertFalse(managed_file.exists())
            self.assertFalse(delete_task_file({"file_path": str(outside_file)}, cfg))
            self.assertTrue(outside_file.exists())


class TestQueueDB(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = QueueDB(self.root / "queue.db")
        self.sample = self.root / "hello.txt"
        self.sample.write_text("hello tailsendbox", encoding="utf-8")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_task_lifecycle_and_max_attempts(self):
        task = self.db.add_task(self.sample, "phone-a", mode="auto", source="cli")
        self.assertEqual(task["status"], "pending")
        # Duplicate active task returns existing
        dup = self.db.add_task(self.sample, "phone-a", mode="auto", source="cli")
        self.assertEqual(dup["id"], task["id"])

        self.db.mark_sending(task["id"])
        self.assertEqual(self.db.get_task(task["id"])["status"], "sending")
        # Crash recovery
        recovered = self.db.reset_stale_sending()
        self.assertEqual(recovered, 1)
        self.assertEqual(self.db.get_task(task["id"])["status"], "pending")

        # Fail twice
        self.db.mark_sending(task["id"])
        self.db.mark_failed(task["id"], "timeout", backoff_sec=0)
        self.assertEqual(len(self.db.get_pending_tasks(max_attempts=2)), 0)
        self.assertEqual(len(self.db.get_pending_tasks(max_attempts=5)), 1)

        # Manual retry resets attempts to 0
        self.db.reset_for_manual_retry(task["id"])
        refreshed = self.db.get_task(task["id"])
        self.assertEqual(refreshed["attempts"], 0)
        self.assertEqual(refreshed["status"], "pending")

        # Delivered & clear_completed
        self.db.mark_delivered(task["id"], "localsend")
        cleared = self.db.clear_completed()
        self.assertEqual(len(cleared), 1)
        self.assertIsNone(self.db.get_task(task["id"]))

    def test_notes_crud(self):
        note = self.db.add_note("https://example.com", source="cli")
        notes = self.db.list_notes()
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["content"], "https://example.com")
        self.assertTrue(self.db.delete_note(note["id"]))
        self.assertEqual(self.db.list_notes(), [])


class TestHTTPService(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.outbox = self.root / "outbox"
        self.upload = self.root / "upload"
        self.outbox.mkdir()
        self.upload.mkdir()
        self.db = QueueDB(self.root / "queue.db")
        self.cfg = {
            "outbox_dir": str(self.outbox),
            "upload_dir": str(self.upload),
            "auth_token": "",
            "max_upload_mb": 10,
            "devices": [],
        }
        self.ctx = HTTPContext(self.cfg, self.db, daemon=None, ts_ip="", port=0)
        self.server = TailSendHTTPServer(("127.0.0.1", 0), self.ctx)
        self.port = self.server.server_address[1]
        self.ctx.port = self.port
        import threading
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.db.close()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, body: bytes | None = None, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()

    def test_range_download_and_etag(self):
        sample = self.outbox / "data.bin"
        sample.write_bytes(b"0123456789ABCDEF")
        task = self.db.add_task(sample, "phone", mode="web")

        status, hdrs, data = self._req("GET", f"/dl/{task['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(data, b"0123456789ABCDEF")
        etag = hdrs["ETag"]

        # Partial range
        status, hdrs, data = self._req("GET", f"/dl/{task['id']}", headers={"Range": "bytes=4-9"})
        self.assertEqual(status, 206)
        self.assertEqual(data, b"456789")
        self.assertEqual(hdrs["Content-Range"], "bytes 4-9/16")

        # Suffix range
        status, hdrs, data = self._req("GET", f"/dl/{task['id']}", headers={"Range": "bytes=-4"})
        self.assertEqual(status, 206)
        self.assertEqual(data, b"CDEF")

        # Unsatisfiable range
        status, _, _ = self._req("GET", f"/dl/{task['id']}", headers={"Range": "bytes=100-200"})
        self.assertEqual(status, 416)

        # If-None-Match 304
        status, _, _ = self._req("GET", f"/dl/{task['id']}", headers={"If-None-Match": etag})
        self.assertEqual(status, 304)

    def test_streaming_upload_and_inbox(self):
        payload = b"streamed-file-content-12345"
        status, _, raw = self._req(
            "POST",
            "/api/upload?name=test%20file.txt",
            body=payload,
            headers={"Content-Type": "application/octet-stream"},
        )
        self.assertEqual(status, 200)
        info = json.loads(raw)
        self.assertTrue(info["ok"])
        self.assertEqual(info["name"], "test file.txt")
        self.assertEqual((self.upload / "test file.txt").read_bytes(), payload)

        # Inbox list & download
        status, _, raw = self._req("GET", "/api/inbox")
        self.assertEqual(status, 200)
        inbox = json.loads(raw)
        self.assertEqual(len(inbox), 1)

        status, _, downloaded = self._req("GET", "/inbox/test%20file.txt")
        self.assertEqual(status, 200)
        self.assertEqual(downloaded, payload)

    def test_notes_api_and_auth_token(self):
        self.cfg["auth_token"] = "secret-pin-42"
        # Without token -> 401
        status, _, _ = self._req("GET", "/api/notes")
        self.assertEqual(status, 401)
        # Homepage still loads so user can enter token
        status, _, _ = self._req("GET", "/")
        self.assertEqual(status, 200)
        # With Bearer token -> 200
        auth = {"Authorization": "Bearer secret-pin-42", "Content-Type": "application/json"}
        status, hdrs, raw = self._req(
            "POST", "/api/notes", body=json.dumps({"content": "hello note"}).encode("utf-8"), headers=auth
        )
        self.assertEqual(status, 200)
        self.assertNotIn("Python/", hdrs.get("Server", ""))
        note_id = json.loads(raw)["note"]["id"]
        self.assertEqual(self._req("GET", "/api/notes?token=secret-pin-42")[0], 401)
        status, headers, _ = self._req("POST", "/api/login", headers=auth)
        self.assertEqual(status, 200)
        cookie = headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertNotIn("secret-pin-42", cookie)
        session = {"Cookie": cookie.split(";")[0]}
        self.assertEqual(self._req("GET", "/api/notes", headers=session)[0], 200)
        (self.upload / "sample.txt").write_text("safe")
        self.assertEqual(self._req("GET", "/inbox/sample.txt", headers=session)[2], b"safe")
        from unittest.mock import patch
        import time
        with patch("time.time", return_value=time.time() + 9 * 3600):
            self.assertEqual(self._req("GET", "/api/notes", headers=session)[0], 401)
        self.cfg["auth_token"] = "new-secret"
        self.assertEqual(self._req("GET", "/api/notes", headers=session)[0], 401)
        self.cfg["auth_token"] = "secret-pin-42"
        status, _, _ = self._req("GET", "/api/notes", headers={"Cookie": "tsb_token=secret-pin-42"})
        self.assertEqual(status, 401)
        # X-Auth-Token auth
        status, _, _ = self._req("DELETE", f"/api/notes/{note_id}", headers={"X-Auth-Token": "secret-pin-42"})
        self.assertEqual(status, 200)

    def test_security_hardening(self):
        # /api/files must not expose local file_path
        sample = self.outbox / "secret.txt"
        sample.write_text("abc", encoding="utf-8")
        self.db.add_task(sample, "phone", mode="web")
        status, hdrs, raw = self._req("GET", "/api/files")
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get("Server"), "TailSendBox/3.1")
        items = json.loads(raw)
        self.assertEqual(len(items), 1)
        self.assertNotIn("file_path", items[0])

        # Path traversal on /inbox/ returns 404
        status, _, _ = self._req("GET", "/inbox/..%2f..%2fetc%2fpasswd")
        self.assertEqual(status, 404)

        # Oversized upload returns 413 with Connection: close
        self.cfg["max_upload_mb"] = 1
        status, hdrs, _ = self._req(
            "POST",
            "/api/upload?name=huge.bin",
            body=b"",
            headers={"Content-Length": str(2 * 1024 * 1024), "Content-Type": "application/octet-stream"},
        )
        self.assertEqual(status, 413)
        self.assertEqual(hdrs.get("Connection", "").lower(), "close")

        # Static mascot asset serves cleanly and blocks traversal
        status, hdrs, data = self._req("GET", "/assets/mascot_idle.jpg")
        self.assertEqual(status, 200)
        self.assertIn("image/jpeg", hdrs.get("Content-Type", ""))
        self.assertTrue(len(data) > 1000)
        status, _, _ = self._req("GET", "/assets/..%2fconfig.json")
        self.assertEqual(status, 404)

        # UI HTML does not embed ?token= query helper
        status, _, html = self._req("GET", "/")
        self.assertEqual(status, 200)
        self.assertNotIn("withTokenUrl", html.decode("utf-8"))

        # log_message redacts token query param
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            self._req("GET", "/api/status?token=super-secret-value")
        logged = buf.getvalue()
        self.assertNotIn("super-secret-value", logged)
        self.assertNotIn("token=", logged)
        self.assertNotIn("/api/status", logged)

    def test_qr_inline_preview_inbox_mgmt_and_remote_search(self):
        # QR SVG endpoint
        status, hdrs, svg = self._req("GET", "/api/qr?text=http://100.64.0.1:53318")
        self.assertEqual(status, 200)
        self.assertIn("image/svg+xml", hdrs.get("Content-Type", ""))
        self.assertIn(b"<svg", svg)

        # Safe inline preview: txt allowed inline, html forced attachment
        txt_file = self.upload / "readme.txt"
        html_file = self.upload / "evil.html"
        txt_file.write_text("hello preview", encoding="utf-8")
        html_file.write_text("<script>alert(1)</script>", encoding="utf-8")

        status, hdrs, _ = self._req("GET", "/inbox/readme.txt?inline=1")
        self.assertEqual(status, 200)
        self.assertTrue(hdrs.get("Content-Disposition", "").startswith("inline;"))
        self.assertIn("sandbox", hdrs.get("Content-Security-Policy", ""))

        status, hdrs, _ = self._req("GET", "/inbox/evil.html?inline=1")
        self.assertEqual(status, 200)
        self.assertTrue(hdrs.get("Content-Disposition", "").startswith("attachment;"))

        # Inbox zip & delete
        status, _, zip_bytes = self._req("GET", "/api/inbox/zip")
        self.assertEqual(status, 200)
        self.assertTrue(zip_bytes.startswith(b"PK"))

        status, _, _ = self._req("POST", "/api/inbox/delete/evil.html")
        self.assertEqual(status, 200)
        self.assertFalse(html_file.exists())

        # Remote file search + traversal guard + download + enqueue
        docs = self.root / "docs"
        (docs / "sub").mkdir(parents=True)
        (docs / "sub" / "report_2026.pdf").write_bytes(b"%PDF-1.4 sample")
        self.cfg["search_roots"] = [{"name": "Docs", "path": str(docs)}]

        status, _, raw = self._req("GET", "/api/search?q=report+2026&ext=pdf")
        self.assertEqual(status, 200)
        res = json.loads(raw)
        self.assertEqual(res["total_matched"], 1)
        item = res["items"][0]
        self.assertEqual(item["name"], "report_2026.pdf")
        self.assertTrue(item["previewable"])

        # Download matched file
        status, _, pdf_bytes = self._req(
            "GET", f"/api/search/dl?root={item['root_id']}&path={urllib.parse.quote(item['rel_path'])}"
        )
        self.assertEqual(status, 200)
        self.assertEqual(pdf_bytes, b"%PDF-1.4 sample")

        # Traversal & NTFS ADS & sensitive deny-list blocked
        status, _, _ = self._req("GET", f"/api/search/dl?root={item['root_id']}&path=../../etc/passwd")
        self.assertEqual(status, 404)
        status, _, _ = self._req("GET", f"/api/search/dl?root={item['root_id']}&path=sub/report_2026.pdf:ads")
        self.assertEqual(status, 404)

        (docs / ".ssh").mkdir()
        (docs / ".ssh" / "id_rsa").write_text("PRIVATE KEY", encoding="utf-8")
        (docs / ".env").write_text("SECRET=1", encoding="utf-8")
        (docs / "cert.pem").write_text("PEM", encoding="utf-8")
        self._req("POST", "/api/search/reindex")
        status, _, raw = self._req("GET", "/api/search?q=id_rsa")
        self.assertEqual(json.loads(raw)["total_matched"], 0)
        status, _, _ = self._req("GET", f"/api/search/dl?root={item['root_id']}&path=.ssh/id_rsa")
        self.assertEqual(status, 404)
        status, _, _ = self._req("GET", f"/api/search/dl?root={item['root_id']}&path=.env")
        self.assertEqual(status, 404)
        status, _, _ = self._req("GET", f"/api/search/dl?root={item['root_id']}&path=cert.pem")
        self.assertEqual(status, 404)

        # Stable root_id: adding another root before docs does not change docs's root_id
        extra = self.root / "extra"
        extra.mkdir()
        self.cfg["search_roots"] = [
            {"name": "Extra", "path": str(extra)},
            {"name": "Docs", "path": str(docs)},
        ]
        status, _, pdf_bytes2 = self._req(
            "GET", f"/api/search/dl?root={item['root_id']}&path={urllib.parse.quote(item['rel_path'])}"
        )
        self.assertEqual(status, 200)
        self.assertEqual(pdf_bytes2, b"%PDF-1.4 sample")

        # Enqueue matched file
        status, _, raw = self._req(
            "POST",
            "/api/search/enqueue",
            body=json.dumps({"root_id": item["root_id"], "rel_path": item["rel_path"]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["ok"])

        task_id = json.loads(raw)["task_id"]
        self.db.mark_failed(task_id, str(docs))
        _, _, marked = self._req("POST", "/api/mark/" + task_id, body=b'{"action":"retry"}')
        with self.subTest("task metadata"):
            self.assertNotIn(b'"file_path"', marked)
        self.cfg["search_roots"] = []
        self.assertEqual(self._req("GET", "/dl/" + task_id)[0], 404)

    def test_v22_multi_target_relay_refcount_and_peer_antiloop(self):
        # Configure two authorized mock devices for the test
        self.cfg["devices"] = [
            {"name": "phoneA", "hostname": "phoneA", "ip4": "100.64.0.10", "enabled": True},
            {"name": "phoneB", "hostname": "phoneB", "ip4": "100.64.0.11", "enabled": True},
        ]
        # 1. Multi-target upload creates 1 shared file + 2 tasks in same batch
        payload = b"shared-mesh-payload-xyz"
        status, _, raw = self._req(
            "POST",
            "/api/upload?name=mesh.txt&targets=phoneA,phoneB",
            body=payload,
            headers={"Content-Type": "application/octet-stream"},
        )
        self.assertEqual(status, 200)
        info = json.loads(raw)
        self.assertTrue(info["ok"])
        self.assertTrue(info["batch_id"])
        self.assertEqual(len(info["relay_tasks"]), 2)
        t1_id = info["relay_tasks"][0]["id"]
        t2_id = info["relay_tasks"][1]["id"]
        backing = Path(self.db.get_task(t1_id)["file_path"])
        self.assertTrue(backing.is_file())

        # 2. Deleting first target task must NOT delete shared backing file
        status, _, _ = self._req(
            "POST",
            f"/api/mark/{t1_id}",
            body=json.dumps({"action": "delete"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(backing.is_file())

        # 3. Deleting last target task removes shared backing file
        status, _, _ = self._req(
            "POST",
            f"/api/mark/{t2_id}",
            body=json.dumps({"action": "delete"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        self.assertFalse(backing.exists())

        # 4. /api/node + /api/peer/recv anti-loop & msg_id deduplication
        status, _, raw = self._req("GET", "/api/node")
        self.assertEqual(status, 200)
        node_id = json.loads(raw)["node_id"]
        self.assertTrue(node_id)

        # Origin == self -> 409 loop rejected
        status, _, _ = self._req(
            "POST",
            "/api/peer/recv?name=loop.txt",
            body=b"abc",
            headers={"X-TSB-Origin": node_id, "X-TSB-Hop": "0", "X-TSB-Msg-Id": "m1"},
        )
        self.assertEqual(status, 409)

        # Hop >= 1 -> 409 loop rejected
        status, _, _ = self._req(
            "POST",
            "/api/peer/recv?name=hop.txt",
            body=b"abc",
            headers={"X-TSB-Origin": "remote-node-1", "X-TSB-Hop": "1", "X-TSB-Msg-Id": "m2"},
        )
        self.assertEqual(status, 409)

        # Valid peer receive + idempotent dedup on retry
        status, _, raw = self._req(
            "POST",
            "/api/peer/recv?name=from_pc2.txt",
            body=b"hello-from-pc2",
            headers={"X-TSB-Origin": "remote-node-1", "X-TSB-Hop": "0", "X-TSB-Msg-Id": "msg-uniq-1"},
        )
        self.assertEqual(status, 200)
        self.assertEqual((self.upload / "from_pc2.txt").read_bytes(), b"hello-from-pc2")

        status, _, raw = self._req(
            "POST",
            "/api/peer/recv?name=from_pc2.txt",
            body=b"hello-from-pc2",
            headers={"X-TSB-Origin": "remote-node-1", "X-TSB-Hop": "0", "X-TSB-Msg-Id": "msg-uniq-1"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw).get("dedup"))
        self.assertFalse((self.upload / "from_pc2_1.txt").exists())


class TestZipBundler(unittest.TestCase):
    def test_zip_paths_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "album"
            src.mkdir()
            (src / "1.txt").write_text("one", encoding="utf-8")
            (src / "ignore.tmp").write_text("skip", encoding="utf-8")
            outbox = root / "outbox"
            outbox.mkdir()
            zip_path = tailsend._zip_paths([src], outbox)
            self.assertTrue(zip_path.is_file())
            with zipfile.ZipFile(zip_path) as zf:
                names = zf.namelist()
            self.assertEqual(names, ["album/1.txt"])


if __name__ == "__main__":
    unittest.main()
