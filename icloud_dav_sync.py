#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
iCloud Drive → Android 单向同步客户端（WebDAV 只读）

对应《iCloud同步方案可行性评估.md》P0 / P1 阶段设计。

设计约束：
  1. 只读：仅发 PROPFIND / GET，绝不向云端写入任何数据。
  2. 单向：远端新增 → 本地新增；远端修改 → 本地覆盖；不删除本地多余文件。
  3. 安全：先写 .part 临时文件，校验大小后原子 os.replace，断电不留半截文件。
  4. 限流：串行请求 + 可配置间隔 + 单日请求上限，降低风控触发概率。
  5. 零依赖：仅用 Python 3 标准库，Termux 上 python3 可直接运行。

用法：
  python3 icloud_dav_sync.py --config config.json --probe
  python3 icloud_dav_sync.py --config config.json --dry-run
  python3 icloud_dav_sync.py --config config.json
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime

LOG = logging.getLogger("icloud-sync")
DAV_NS = {"D": "DAV:"}
PROPFIND_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<d:propfind xmlns:d="DAV:"><d:prop>'
    b'<d:resourcetype/><d:getetag/><d:getlastmodified/><d:getcontentlength/>'
    b'</d:prop></d:propfind>'
)


class SyncError(Exception):
    """通用同步错误。"""


class AuthExpired(SyncError):
    """Cookie 失效（401/403），需重新登录取凭据。"""


class ShardSwitch(SyncError):
    """服务器返回 421，需切换 WebDAV 分片。"""


class BudgetExceeded(SyncError):
    """达到单日请求上限，主动停止以免触发风控。"""


# ---------------------------------------------------------------------------
# 本地状态层
# ---------------------------------------------------------------------------
class StateStore:
    """SQLite 维护 href ↔ 本地路径映射，避免每轮全树重扫。"""

    def __init__(self, db_path: str):
        self.db = sqlite3.connect(db_path)
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS files (
                href          TEXT PRIMARY KEY,
                local_path    TEXT NOT NULL,
                etag          TEXT,
                last_modified TEXT,
                size          INTEGER,
                updated_at    TEXT
            )
            """
        )
        self.db.commit()

    def get(self, href: str):
        row = self.db.execute(
            "SELECT local_path, etag, last_modified, size FROM files WHERE href=?",
            (href,),
        ).fetchone()
        if not row:
            return None
        return {
            "local_path": row[0],
            "etag": row[1],
            "last_modified": row[2],
            "size": row[3],
        }

    def set(self, href: str, local_path: str, etag, last_modified, size):
        self.db.execute(
            """
            INSERT INTO files (href, local_path, etag, last_modified, size, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(href) DO UPDATE SET
                local_path=excluded.local_path,
                etag=excluded.etag,
                last_modified=excluded.last_modified,
                size=excluded.size,
                updated_at=excluded.updated_at
            """,
            (
                href,
                local_path,
                etag,
                last_modified,
                size,
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        self.db.commit()

    def remove(self, href: str):
        self.db.execute("DELETE FROM files WHERE href=?", (href,))
        self.db.commit()

    def close(self):
        self.db.close()


# ---------------------------------------------------------------------------
# WebDAV 客户端
# ---------------------------------------------------------------------------
class DAVClient:
    def __init__(self, cfg: dict):
        account = cfg["account"]
        behavior = cfg.get("behavior", {})
        self.domain = account["domain"]
        self.dsid = str(account["dsid"])
        self.cookies = dict(account.get("cookies", {}))

        self.interval = float(behavior.get("request_interval", 0.3))
        self.timeout = float(behavior.get("timeout", 60))
        self.max_retries = int(behavior.get("max_retries", 5))
        self.max_daily = int(behavior.get("max_daily_requests", 5000))
        self.verify_size = bool(behavior.get("verify_content_length", True))
        self.restore_mtime = bool(behavior.get("restore_mtime", True))

        self.shard = cfg.get("webdav", {}).get("shard")
        self.opener = urllib.request.build_opener()
        self._last_request = 0.0
        self._day_key = datetime.now().strftime("%Y-%m-%d")
        self._day_count = 0
        self.headers = {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
            ),
            "Accept": "*/*",
        }
        self.headers.update(self.cookies)

    # -- 限流 ---------------------------------------------------------------
    def _throttle(self):
        wait = self.interval - (time.time() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        self._last_request = time.time()

    def _check_budget(self):
        today = datetime.now().strftime("%Y-%m-%d")
        if today != self._day_key:
            self._day_key = today
            self._day_count = 0
        if self._day_count >= self.max_daily:
            raise BudgetExceeded(
                f"已达到单日请求上限 {self.max_daily}，本轮停止（避免账号风控）"
            )
        self._day_count += 1

    # -- 底层请求 -----------------------------------------------------------
    def request(self, method, url, headers=None, data=None):
        """返回 (status, response_headers, response)，response 需调用方关闭。"""
        self._check_budget()
        last_error = None
        for attempt in range(1, self.max_retries + 1):
            self._throttle()
            req_headers = dict(self.headers)
            if headers:
                req_headers.update(headers)
            req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
            try:
                resp = self.opener.open(req, timeout=self.timeout)
                self._last_request = time.time()
                LOG.debug("%s %s -> %s", method, url, resp.status)
                return resp.status, resp.headers, resp
            except urllib.error.HTTPError as exc:
                self._last_request = time.time()
                body = ""
                try:
                    body = exc.read(512).decode("utf-8", "replace")
                except Exception:
                    pass
                if exc.code == 421:
                    exc.close()
                    raise ShardSwitch(f"421 分片切换: {url}")
                if exc.code in (401, 403):
                    exc.close()
                    raise AuthExpired(
                        f"Cookie 已失效（HTTP {exc.code}），请重新登录并更新凭据: {body[:200]}"
                    )
                if exc.code == 429 or exc.code >= 500:
                    wait = min(2 ** attempt, 60)
                    LOG.warning(
                        "HTTP %s，第 %d/%d 次退避 %.0fs: %s",
                        exc.code, attempt, self.max_retries, wait, body[:120],
                    )
                    exc.close()
                    last_error = f"HTTP {exc.code}"
                    time.sleep(wait)
                    continue
                exc.close()
                raise SyncError(f"HTTP {exc.code} {method} {url}: {body[:200]}")
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                wait = min(2 ** attempt, 60)
                LOG.warning(
                    "网络异常，第 %d/%d 次退避 %.0fs: %s",
                    attempt, self.max_retries, wait, exc,
                )
                last_error = str(exc)
                time.sleep(wait)
        raise SyncError(f"请求重试耗尽: {method} {url} ({last_error})")

    # -- URL 与分片 ---------------------------------------------------------
    def base_url(self):
        if not self.shard:
            raise SyncError("尚未确定分片，请先执行 --probe")
        return f"https://p{self.shard:02d}-webdav.{self.domain}"

    def absolute_url(self, href: str):
        if href.startswith("http://") or href.startswith("https://"):
            return href
        if href.startswith("/"):
            return f"https://p{self.shard:02d}-webdav.{self.domain}{href}"
        return self.base_url() + "/" + href

    def discover(self, candidates=None):
        """探测可用分片与入口路径，返回 (shard, path)。"""
        if not candidates:
            candidates = [
                f"/{self.dsid}/principal/",
                f"/{self.dsid}/",
                "/",
            ]
        # 允许配置里用 {dsid} 占位符
        candidates = [c.replace("{dsid}", self.dsid) for c in candidates]
        for n in range(1, 100):
            shard_host = f"https://p{n:02d}-webdav.{self.domain}"
            sw = False
            for path in candidates:
                url = shard_host + path
                try:
                    status, _, resp = self.request(
                        "PROPFIND", url, headers={"Depth": "0"}, data=PROPFIND_BODY
                    )
                    body = resp.read()
                    resp.close()
                    entries = self.parse_multistatus(body)
                    if status in (200, 207):
                        self.shard = n
                        LOG.info("分片探测成功：p%02d，入口 %s（返回 %d 条目）", n, path, len(entries))
                        return n, path
                    LOG.debug("分片 p%02d 入口 %s 返回 %s", n, path, status)
                except ShardSwitch:
                    sw = True
                    break
                except (AuthExpired, BudgetExceeded):
                    raise
                except SyncError as exc:
                    LOG.debug("分片 p%02d 入口 %s 失败：%s", n, path, exc)
            if sw:
                continue
        raise SyncError("所有分片与入口路径均探测失败：请确认 Cookie/DSID 有效，或改用 /{dsid}/ 直接入口")

    # -- PROPFIND -----------------------------------------------------------
    @staticmethod
    def parse_multistatus(body: bytes):
        """解析 207 Multi-Status，返回条目列表。"""
        try:
            root = ET.fromstring(body)
        except ET.ParseError as exc:
            raise SyncError(f"PROPFIND 返回 XML 解析失败: {exc}") from exc

        entries = []
        for resp in root.findall("D:response", DAV_NS):
            href = resp.findtext("D:href", namespaces=DAV_NS)
            if not href:
                continue
            href = urllib.parse.unquote(href)

            props = {}
            for propstat in resp.findall("D:propstat", DAV_NS):
                status = propstat.findtext("D:status", namespaces=DAV_NS) or ""
                if "200" not in status:
                    continue
                prop = propstat.find("D:prop", DAV_NS)
                if prop is None:
                    continue
                for child in prop:
                    tag = child.tag.split("}")[-1]
                    props[tag] = child

            def text_of(tag):
                node = props.get(tag)
                return node.text if node is not None and node.text else None

            resourcetype = props.get("resourcetype")
            is_dir = (
                resourcetype is not None
                and resourcetype.find("D:collection", DAV_NS) is not None
            )
            size_raw = text_of("getcontentlength")
            entries.append(
                {
                    "href": href,
                    "etag": text_of("getetag"),
                    "last_modified": text_of("getlastmodified"),
                    "size": int(size_raw) if size_raw and size_raw.isdigit() else None,
                    "is_dir": is_dir,
                }
            )
        return entries

    def propfind(self, path, depth=1):
        status, _, resp = self.request(
            "PROPFIND",
            self.absolute_url(path),
            headers={"Depth": str(depth)},
            data=PROPFIND_BODY,
        )
        try:
            body = resp.read()
        finally:
            resp.close()
        if status not in (200, 207):
            raise SyncError(f"PROPFIND 返回 HTTP {status}: {path}")
        return self.parse_multistatus(body)

    # -- 下载（含 Range 续传） ----------------------------------------------
    def download(self, href, dest_part, expected_size):
        headers = {}
        mode = "wb"
        start = 0
        if os.path.isfile(dest_part):
            partial = os.path.getsize(dest_part)
            if expected_size is not None and partial >= expected_size:
                os.remove(dest_part)
                partial = 0
            if partial > 0:
                start = partial
                headers["Range"] = f"bytes={start}-"
                mode = "ab"

        status, resp_headers, resp = self.request("GET", self.absolute_url(href), headers=headers)
        try:
            if status == 206 and start > 0:
                LOG.info("断点续传：从 %d 字节继续 %s", start, href)
            elif status == 200:
                if start > 0:
                    LOG.info("服务器不支持 Range，从头下载 %s", href)
                start = 0
                mode = "wb"
            else:
                raise SyncError(f"GET 返回 HTTP {status}: {href}")

            os.makedirs(os.path.dirname(dest_part) or ".", exist_ok=True)
            with open(dest_part, mode) as handle:
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    handle.write(chunk)
        finally:
            resp.close()

        actual = os.path.getsize(dest_part)
        if self.verify_size and expected_size is not None and actual != expected_size:
            raise SyncError(
                f"大小校验失败 {href}: 期望 {expected_size}，实际 {actual}（保留 .part 供续传）"
            )
        return actual

    @staticmethod
    def apply_mtime(path, http_date):
        if not http_date:
            return
        try:
            ts = parsedate_to_datetime(http_date).timestamp()
            os.utime(path, (ts, ts))
        except Exception as exc:  # mtime 回写失败不应影响下载结果
            LOG.debug("mtime 回写失败 %s: %s", path, exc)


# ---------------------------------------------------------------------------
# 同步引擎
# ---------------------------------------------------------------------------
class SyncEngine:
    def __init__(self, client: DAVClient, state: StateStore, cfg: dict, dry_run=False):
        self.client = client
        self.state = state
        self.dry_run = dry_run
        local_cfg = cfg.get("local", {})
        self.target_dir = os.path.abspath(os.path.expanduser(local_cfg["target_dir"]))
        self.max_depth = int(cfg.get("behavior", {}).get("max_depth", 20))
        self.stats = {"added": 0, "updated": 0, "skipped": 0, "failed": 0, "dirs": 0}
        self.root_path = (cfg.get("webdav", {}).get("root_path") or "").rstrip("/") or None
        self.seen = set()

    def local_path_of(self, href: str):
        # 本地目录结构以「同步根」为基准，而非 DSID；这样同步子目录时不会多出一层。
        prefix = self.root_path or f"/{self.client.dsid}"
        rel = href[len(prefix):] if href.startswith(prefix) else href
        if rel == href and rel.startswith(f"/{self.client.dsid}"):
            rel = rel[len(f"/{self.client.dsid}"):]
        rel = rel.lstrip("/")
        if not rel:
            rel = "index"
        # 防止路径穿越
        parts = [p for p in rel.split("/") if p not in ("", ".", "..")]
        return os.path.join(self.target_dir, *parts)

    def needs_download(self, entry, local, record):
        if not os.path.isfile(local):
            return True, "本地缺失"
        if not record:
            return True, "无状态记录"

        remote_etag = entry.get("etag")
        if remote_etag:
            # 远端有 etag：它优先于 last-modified。
            # etag 一致且本地大小吻合 → 跳过；etag 变化 → 必须重下，不能退化到时间判定。
            if record.get("etag") == remote_etag:
                if entry.get("size") is None or os.path.getsize(local) == entry["size"]:
                    return False, "etag 一致"
            return True, "etag 变化"

        # 远端无 etag 才退化到 last-modified + content-length
        remote_lm = entry.get("last_modified")
        if remote_lm and record.get("last_modified") == remote_lm:
            if entry.get("size") is not None and os.path.getsize(local) == entry["size"]:
                return False, "last-modified 与大小一致"

        return True, "远端已变更"

    def run(self, start_path: str):
        self.root_path = start_path.rstrip("/") or "/"
        LOG.info("同步开始：远端 %s → 本地 %s%s", self.root_path, self.target_dir, "（dry-run）" if self.dry_run else "")
        if not self.dry_run:
            os.makedirs(self.target_dir, exist_ok=True)
        try:
            self.walk(self.root_path, 0)
        except (AuthExpired, BudgetExceeded):
            raise
        return self.stats

    def walk(self, remote_path, depth):
        if depth > self.max_depth:
            LOG.warning("达到最大深度 %d，停止下探：%s", self.max_depth, remote_path)
            return
        if remote_path in self.seen:
            LOG.debug("跳过已访问路径（防循环）：%s", remote_path)
            return
        self.seen.add(remote_path)

        entries = self.client.propfind(remote_path, 1)
        for entry in entries:
            href = entry["href"]
            if href.rstrip("/") == self.root_path.rstrip("/"):
                continue
            local = self.local_path_of(href)

            if entry["is_dir"]:
                self.stats["dirs"] += 1
                if not self.dry_run:
                    os.makedirs(local, exist_ok=True)
                self.walk(href.rstrip("/"), depth + 1)
                continue

            self.sync_file(entry, local)

    def sync_file(self, entry, local):
        href = entry["href"]
        record = self.state.get(href)
        need, reason = self.needs_download(entry, local, record)
        if not need:
            self.stats["skipped"] += 1
            LOG.debug("跳过 %s（%s）", href, reason)
            return

        # 以本地文件是否存在区分新增/更新：本地已有文件即视为覆盖更新。
        action = "新增" if not os.path.isfile(local) else "更新"
        LOG.info("%s %s → %s（%s）", action, href, local, reason)
        if self.dry_run:
            self.stats["added" if action == "新增" else "updated"] += 1
            return

        part = local + ".part"
        try:
            size = self.client.download(href, part, entry.get("size"))
            os.replace(part, local)
            if self.client.restore_mtime:
                self.client.apply_mtime(local, entry.get("last_modified"))
            self.state.set(href, local, entry.get("etag"), entry.get("last_modified"), size)
            self.stats["added" if action == "新增" else "updated"] += 1
        except (AuthExpired, BudgetExceeded):
            raise
        except Exception as exc:
            self.stats["failed"] += 1
            LOG.error("下载失败 %s: %s（.part 已保留，可续传）", href, exc)


# ---------------------------------------------------------------------------
# 配置与入口
# ---------------------------------------------------------------------------
def load_config(path):
    with open(path, "r", encoding="utf-8") as handle:
        cfg = json.load(handle)
    for key in ("account", "local"):
        if key not in cfg:
            raise SyncError(f"配置缺少 {key} 段")
    account = cfg["account"]
    if not account.get("domain") or not account.get("dsid"):
        raise SyncError("account.domain 与 account.dsid 为必填项")
    if not account.get("cookies"):
        raise SyncError("account.cookies 为空：请先登录 iCloud 网页版并抓取凭据")
    if not cfg["local"].get("target_dir"):
        raise SyncError("local.target_dir 为必填项")
    return cfg


def build_parser():
    parser = argparse.ArgumentParser(
        description="iCloud Drive → Android 单向同步（WebDAV 只读，零第三方依赖）"
    )
    parser.add_argument("--config", default="config.json", help="配置文件路径（默认 config.json）")
    parser.add_argument("--probe", action="store_true", help="仅探测分片与入口路径，不下载")
    parser.add_argument("--dry-run", action="store_true", help="只比对并输出差异清单，不写文件")
    parser.add_argument("--path", help="覆盖配置中的远端起始路径")
    parser.add_argument("--verbose", action="store_true", help="输出调试日志")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    try:
        cfg = load_config(args.config)
        client = DAVClient(cfg)

        state_path = os.path.abspath(
            os.path.expanduser(cfg["local"].get("state_db", "sync_state.sqlite3"))
        )
        os.makedirs(os.path.dirname(state_path) or ".", exist_ok=True)

        if args.probe:
            shard, path = client.discover(
                cfg.get("webdav", {}).get("candidates")
            )
            print(json.dumps({"shard": f"p{shard:02d}", "root_path": path}, ensure_ascii=False))
            return 0

        if not client.shard:
            raise SyncError("未配置 webdav.shard，请先执行 --probe 并把结果写入配置")

        state = StateStore(state_path)
        try:
            start_path = args.path or cfg.get("webdav", {}).get("root_path")
            if start_path:
                start_path = start_path.replace("{dsid}", client.dsid)
            if not start_path:
                raise SyncError("缺少远端起始路径：请使用 --path 或配置 webdav.root_path")
            engine = SyncEngine(client, state, cfg, dry_run=args.dry_run)
            stats = engine.run(start_path)
            print(json.dumps(stats, ensure_ascii=False))
        finally:
            state.close()
        return 0
    except AuthExpired as exc:
        LOG.error("凭据失效：%s", exc)
        return 3
    except BudgetExceeded as exc:
        LOG.error("触发限流保护：%s", exc)
        return 4
    except SyncError as exc:
        LOG.error("%s", exc)
        return 2
    except KeyboardInterrupt:
        LOG.warning("用户中断")
        return 130


if __name__ == "__main__":
    sys.exit(main())
