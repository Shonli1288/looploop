"""SQLite 数据层：收集箱 inbox_item。

单文件数据库，路径由环境变量 LOOPLOOP_DB 配置，默认 data/looploop.db。
去重靠两条线：规范化 URL（normalized_url）与内容哈希（content_hash）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

SOURCE_TYPES = ("note", "x_post", "web_link", "file")
STATUSES = ("pending", "distilled", "archived")

_TRACKING_PARAMS = {"fbclid", "gclid", "ref", "ref_src", "s", "t"}


def default_db_path() -> Path:
    return Path(os.environ.get("LOOPLOOP_DB", "data/looploop.db"))


def normalize_url(url: str) -> str:
    """规范化 URL 用于去重：小写 scheme/host、去跟踪参数与 fragment、排序 query。"""
    parsed = urlparse(url.strip())
    scheme = (parsed.scheme or "https").lower()
    host = (parsed.hostname or "").lower()
    host = host.removeprefix("www.")
    port = parsed.port
    netloc = host
    if port and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
        netloc = f"{host}:{port}"
    path = parsed.path.rstrip("/") or "/"
    query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS
    ]
    query.sort()
    return urlunparse((scheme, netloc, path, "", urlencode(query), ""))


def content_hash(content: str) -> str:
    normalized = re.sub(r"\s+", " ", content.strip().lower())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def parse_tags(raw: str | list[str] | None) -> list[str]:
    if raw is None:
        return []
    parts = raw if isinstance(raw, list) else re.split(r"[,，、\s]+", raw)
    seen: list[str] = []
    for part in parts:
        tag = part.strip().lstrip("#")
        if tag and tag not in seen:
            seen.append(tag)
    return seen[:10]


class InboxDB:
    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else default_db_path()
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS inbox_item (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_type TEXT NOT NULL DEFAULT 'note',
                source_url TEXT,
                normalized_url TEXT,
                author TEXT,
                title TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT '',
                tags TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'pending',
                content_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_inbox_status ON inbox_item(status);
            CREATE INDEX IF NOT EXISTS idx_inbox_created ON inbox_item(created_at DESC);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_inbox_norm_url
                ON inbox_item(normalized_url) WHERE normalized_url IS NOT NULL;
            CREATE UNIQUE INDEX IF NOT EXISTS idx_inbox_hash ON inbox_item(content_hash);
            """
        )
        self._conn.commit()

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> dict:
        item = dict(row)
        try:
            item["tags"] = json.loads(item["tags"] or "[]")
        except json.JSONDecodeError:
            item["tags"] = []
        return item

    def find_duplicate(
        self, *, normalized_url: str | None, digest: str
    ) -> dict | None:
        if normalized_url:
            row = self._conn.execute(
                "SELECT * FROM inbox_item WHERE normalized_url = ?", (normalized_url,)
            ).fetchone()
            if row:
                return self._row_to_item(row)
        row = self._conn.execute(
            "SELECT * FROM inbox_item WHERE content_hash = ?", (digest,)
        ).fetchone()
        return self._row_to_item(row) if row else None

    def add_item(
        self,
        *,
        source_type: str = "note",
        source_url: str | None = None,
        author: str | None = None,
        title: str = "",
        content: str = "",
        tags: str | list[str] | None = None,
    ) -> tuple[dict, bool]:
        """入库。返回 (条目, 是否新建)；重复时返回已有条目与 False。"""
        if source_type not in SOURCE_TYPES:
            source_type = "note"
        content = content.strip()
        title = title.strip() or (content.splitlines()[0][:80] if content else "未命名")
        normalized = normalize_url(source_url) if source_url else None
        # 链接条目正文可能抓取失败为空，此时用规范化 URL 参与哈希，避免空内容互相去重
        digest = content_hash(content or normalized or title)
        existing = self.find_duplicate(normalized_url=normalized, digest=digest)
        if existing:
            return existing, False
        created_at = datetime.now(UTC).astimezone().isoformat(timespec="seconds")
        try:
            cur = self._conn.execute(
                """INSERT INTO inbox_item
                   (source_type, source_url, normalized_url, author, title, content,
                    tags, status, content_hash, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
                (
                    source_type,
                    source_url,
                    normalized,
                    author,
                    title,
                    content,
                    json.dumps(parse_tags(tags), ensure_ascii=False),
                    digest,
                    created_at,
                ),
            )
            self._conn.commit()
        except sqlite3.IntegrityError:
            existing = self.find_duplicate(normalized_url=normalized, digest=digest)
            if existing:
                return existing, False
            raise
        return self.get_item(cur.lastrowid), True

    def get_item(self, item_id: int) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM inbox_item WHERE id = ?", (item_id,)
        ).fetchone()
        return self._row_to_item(row) if row else None

    def list_items(
        self,
        *,
        query: str = "",
        status: str = "",
        tag: str = "",
        limit: int = 200,
    ) -> list[dict]:
        clauses: list[str] = []
        params: list = []
        if status in STATUSES:
            clauses.append("status = ?")
            params.append(status)
        if tag:
            clauses.append("tags LIKE ?")
            params.append(f'%"{tag}"%')
        if query:
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{escaped}%"
            clauses.append(
                "(title LIKE ? ESCAPE '\\' OR content LIKE ? ESCAPE '\\'"
                " OR author LIKE ? ESCAPE '\\' OR source_url LIKE ? ESCAPE '\\'"
                " OR tags LIKE ? ESCAPE '\\')"
            )
            params.extend([like] * 5)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._conn.execute(
            f"SELECT * FROM inbox_item {where} ORDER BY created_at DESC, id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
        return [self._row_to_item(r) for r in rows]

    def all_tags(self) -> list[str]:
        rows = self._conn.execute("SELECT tags FROM inbox_item").fetchall()
        counts: dict[str, int] = {}
        for row in rows:
            for tag in json.loads(row["tags"] or "[]"):
                counts[tag] = counts.get(tag, 0) + 1
        return [t for t, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]

    def counts(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT status, COUNT(*) AS n FROM inbox_item GROUP BY status"
        ).fetchall()
        result = {s: 0 for s in STATUSES}
        for row in rows:
            result[row["status"]] = row["n"]
        result["all"] = sum(result[s] for s in STATUSES)
        return result

    def set_status(self, item_id: int, status: str) -> dict | None:
        if status not in STATUSES:
            return self.get_item(item_id)
        self._conn.execute(
            "UPDATE inbox_item SET status = ? WHERE id = ?", (status, item_id)
        )
        self._conn.commit()
        return self.get_item(item_id)

    def delete_item(self, item_id: int) -> bool:
        cur = self._conn.execute("DELETE FROM inbox_item WHERE id = ?", (item_id,))
        self._conn.commit()
        return cur.rowcount > 0

    def close(self) -> None:
        self._conn.close()
