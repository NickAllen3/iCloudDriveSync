#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线自测：用模拟 WebDAV 响应验证核心逻辑，不需要账号凭据。"""

import os
import sqlite3
import tempfile
import unittest
from unittest import mock

import icloud_dav_sync as mod


MULTISTATUS = b"""<?xml version="1.0" encoding="utf-8"?>
<d:multistatus xmlns:d="DAV:">
  <d:response>
    <d:href>/DS123/A/%E6%96%87%E6%A1%A3.txt</d:href>
    <d:propstat>
      <d:prop>
        <d:resourcetype/>
        <d:getetag>"etag-1"</d:getetag>
        <d:getlastmodified>Tue, 09 Dec 2025 10:00:00 GMT</d:getlastmodified>
        <d:getcontentlength>11</d:getcontentlength>
      </d:prop>
      <d:status>HTTP/1.1 200 OK</d:status>
    </d:propstat>
  </d:response>
  <d:response>
    <d:href>/DS123/A/sub/</d:href>
    <d:propstat>
      <d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop>
      <d:status>HTTP/1.1 200 OK</d:status>
    </d:propstat>
  </d:response>
  <d:response>
    <d:href>/DS123/A/ignored.txt</d:href>
    <d:propstat>
      <d:prop><d:getetag>"etag-x"</d:getetag></d:prop>
      <d:status>HTTP/1.1 404 Not Found</d:status>
    </d:propstat>
  </d:response>
</d:multistatus>"""


def make_cfg(tmp):
    return {
        "account": {
            "domain": "icloud.com.cn",
            "dsid": "DS123",
            "cookies": {"X-APPLE-WEBAUTH-TOKEN": "fake"},
        },
        "local": {
            "target_dir": os.path.join(tmp, "sync"),
            "state_db": os.path.join(tmp, "state.sqlite3"),
        },
        "webdav": {"shard": 1, "root_path": "/DS123/A/"},
        "behavior": {"request_interval": 0, "verify_content_length": True, "restore_mtime": True},
    }


class ParseTest(unittest.TestCase):
    def test_parse_multistatus(self):
        entries = mod.DAVClient.parse_multistatus(MULTISTATUS)
        self.assertEqual(len(entries), 3)
        by_href = {e["href"]: e for e in entries}
        f = by_href["/DS123/A/文档.txt"]
        self.assertEqual(f["etag"], '"etag-1"')
        self.assertEqual(f["size"], 11)
        self.assertFalse(f["is_dir"])
        self.assertTrue(by_href["/DS123/A/sub/"]["is_dir"])
        # 404 propstat 中的 etag 不应被采纳
        self.assertIsNone(by_href["/DS123/A/ignored.txt"]["etag"])


class PathTest(unittest.TestCase):
    def test_local_path_mapping(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp)
            client = mod.DAVClient(cfg)
            engine = mod.SyncEngine(client, mock.Mock(), cfg)
            self.assertEqual(
                engine.local_path_of("/DS123/A/文档.txt"),
                os.path.join(tmp, "sync", "文档.txt"),
            )
            # 路径穿越应被消除
            self.assertEqual(
                engine.local_path_of("/DS123/A/../evil.txt"),
                os.path.join(tmp, "sync", "evil.txt"),
            )


class StateTest(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = mod.StateStore(os.path.join(tmp, "s.sqlite3"))
            state.set("/DS123/A/a.txt", "/local/a.txt", '"e1"', "Tue, 09 Dec 2025 10:00:00 GMT", 11)
            rec = state.get("/DS123/A/a.txt")
            self.assertEqual(rec["etag"], '"e1"')
            self.assertEqual(rec["size"], 11)
            state.remove("/DS123/A/a.txt")
            self.assertIsNone(state.get("/DS123/A/a.txt"))
            state.close()


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = make_cfg(self.tmp.name)
        self.state = mod.StateStore(self.cfg["local"]["state_db"])
        self.client = mod.DAVClient(self.cfg)
        self.entry = {
            "href": "/DS123/A/文档.txt",
            "etag": '"etag-1"',
            "last_modified": "Tue, 09 Dec 2025 10:00:00 GMT",
            "size": 11,
            "is_dir": False,
        }

    def tearDown(self):
        self.state.close()
        self.tmp.cleanup()

    def test_needs_download(self):
        engine = mod.SyncEngine(self.client, self.state, self.cfg)
        local = os.path.join(self.cfg["local"]["target_dir"], "文档.txt")
        # 本地缺失 → 需下载
        self.assertTrue(engine.needs_download(self.entry, local, None)[0])
        os.makedirs(os.path.dirname(local), exist_ok=True)
        with open(local, "wb") as f:
            f.write(b"hello world")
        # 有记录且 etag 一致 → 跳过
        self.state.set(self.entry["href"], local, '"etag-1"', self.entry["last_modified"], 11)
        self.assertFalse(engine.needs_download(self.entry, local, self.state.get(self.entry["href"]))[0])
        # etag 变化 → 重下
        self.state.set(self.entry["href"], local, '"etag-2"', self.entry["last_modified"], 11)
        self.assertTrue(engine.needs_download(self.entry, local, self.state.get(self.entry["href"]))[0])

    def test_atomic_overwrite_and_report(self):
        engine = mod.SyncEngine(self.client, self.state, self.cfg)
        local = os.path.join(self.cfg["local"]["target_dir"], "文档.txt")
        os.makedirs(os.path.dirname(local), exist_ok=True)
        with open(local, "wb") as f:
            f.write(b"old content!!!")

        def fake_download(href, dest_part, expected_size):
            with open(dest_part, "wb") as f:
                f.write(b"new content!!")
            return 13

        with mock.patch.object(self.client, "download", side_effect=fake_download):
            self.client.shard = 1
            engine.sync_file(self.entry, local)

        with open(local, "rb") as f:
            self.assertEqual(f.read(), b"new content!!")
        self.assertFalse(os.path.exists(local + ".part"))
        self.assertEqual(engine.stats["updated"], 1)
        self.assertEqual(self.state.get(self.entry["href"])["etag"], '"etag-1"')

    def test_dry_run_writes_nothing(self):
        cfg = dict(self.cfg)
        engine = mod.SyncEngine(self.client, self.state, cfg, dry_run=True)
        local = os.path.join(cfg["local"]["target_dir"], "文档.txt")
        with mock.patch.object(self.client, "download") as dl:
            engine.sync_file(self.entry, local)
        dl.assert_not_called()
        self.assertFalse(os.path.exists(local))
        self.assertEqual(engine.stats["added"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
