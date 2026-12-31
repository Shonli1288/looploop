"""收集箱测试：入库、去重、搜索、文件导入、链接识别。抓取全部 mock，不走真实网络。"""

import httpx
import pytest
from fastapi.testclient import TestClient

from looploop.db import InboxDB, normalize_url
from looploop.fetch import FetchResult, classify_url, fetch_url, validate_public_url, x_author
from looploop.main import create_app


@pytest.fixture()
def client(tmp_path):
    def fake_fetcher(url: str) -> FetchResult:
        if "x.com" in url:
            return FetchResult("x_post", "@sama 的帖子", "AGI 帖子正文", author="sama")
        return FetchResult("web_link", "示例文章", "这是一篇关于知识管理的文章正文。")

    app = create_app(db_path=tmp_path / "test.db", fetcher=fake_fetcher)
    with TestClient(app) as c:
        yield c


def test_health_and_index(client):
    assert client.get("/health").json()["status"] == "ok"
    resp = client.get("/")
    assert resp.status_code == 200
    assert "收集箱" in resp.text


def test_add_note_and_search(client):
    resp = client.post(
        "/items", data={"text": "今天想到一个产品想法", "tags": "产品, 灵感"},
        headers={"hx-request": "true"},
    )
    assert resp.status_code == 200
    assert "今天想到一个产品想法" in resp.text
    assert "#产品" in resp.text
    assert "产品想法" in client.get("/?q=产品想法").text
    assert "不存在的词" not in client.get("/?q=不存在的词xyz").text.replace("不存在的词xyz", "")
    assert "今天想到" in client.get("/?tag=灵感").text
    assert "今天想到" not in client.get("/?status=archived").text


def test_dedup_note_content(client):
    client.post("/items", data={"text": "重复内容测试"}, headers={"hx-request": "true"})
    resp = client.post("/items", data={"text": "重复内容测试"}, headers={"hx-request": "true"})
    assert "已经收集过了" in resp.text
    assert resp.text.count("重复内容测试") <= 3  # 提示 + 标题 + 正文，不应有第二张卡片
    assert resp.text.count('class="card"') == 1


def test_add_web_link_and_url_dedup(client):
    resp = client.post(
        "/items", data={"text": "https://example.com/article?utm_source=x"},
        headers={"hx-request": "true"},
    )
    assert "示例文章" in resp.text
    assert "链接" in resp.text
    resp2 = client.post(
        "/items", data={"text": "https://www.example.com/article/"},
        headers={"hx-request": "true"},
    )
    assert "已经收集过了" in resp2.text


def test_add_x_post(client):
    resp = client.post(
        "/items", data={"text": "https://x.com/sama/status/123456"},
        headers={"hx-request": "true"},
    )
    assert "X 帖子" in resp.text
    assert "@sama" in resp.text


def test_file_import(client):
    files = [
        ("files", ("笔记一.md", "# 我的第一篇笔记\n\n正文内容一".encode(), "text/markdown")),
        ("files", ("随记.txt", "纯文本随记内容".encode(), "text/plain")),
        ("files", ("不支持.pdf", b"%PDF-fake", "application/pdf")),
    ]
    resp = client.post("/import", files=files, headers={"hx-request": "true"})
    assert "新增 2 条" in resp.text
    assert "我的第一篇笔记" in resp.text
    assert "纯文本随记内容" in resp.text
    resp2 = client.post(
        "/import",
        files=[("files", ("笔记一.md", "# 我的第一篇笔记\n\n正文内容一".encode(), "text/markdown"))],
        headers={"hx-request": "true"},
    )
    assert "跳过重复 1 条" in resp2.text


def test_archive_restore_delete(client):
    client.post("/items", data={"text": "待归档条目"}, headers={"hx-request": "true"})
    db = client.app.state.db
    item_id = db.list_items()[0]["id"]
    resp = client.post(f"/items/{item_id}/archive")
    assert "已归档" in resp.text
    resp = client.post(f"/items/{item_id}/restore")
    assert "待提炼" in resp.text
    client.post(f"/items/{item_id}/delete")
    assert db.get_item(item_id) is None


def test_normalize_url():
    assert normalize_url("HTTPS://www.Example.com/a/?utm_source=x&b=1#frag") == \
        "https://example.com/a?b=1"
    assert normalize_url("https://x.com/sama/status/1?s=20") == \
        "https://x.com/sama/status/1"


def test_x_recognition():
    assert classify_url("https://x.com/sama/status/1") == "x_post"
    assert classify_url("https://twitter.com/karpathy/status/2") == "x_post"
    assert classify_url("https://example.com/post") == "web_link"
    assert x_author("https://x.com/sama/status/1") == "sama"
    assert x_author("https://x.com/home") is None


def test_ssrf_guard():
    public = lambda host: ["93.184.216.34"]
    validate_public_url("https://example.com/a", resolver=public)
    with pytest.raises(ValueError):
        validate_public_url("http://localhost:8000/admin", resolver=public)
    with pytest.raises(ValueError):
        validate_public_url("http://127.0.0.1/admin", resolver=public)
    with pytest.raises(ValueError):
        validate_public_url("http://192.168.1.1/admin", resolver=public)
    with pytest.raises(ValueError):
        validate_public_url("file:///etc/passwd", resolver=public)
    with pytest.raises(ValueError):
        validate_public_url("https://evil.example.com/", resolver=lambda h: ["10.0.0.5"])


def test_fetch_url_with_mock_transport():
    html = """<html><head><title>测试标题</title></head>
    <body><article><h1>测试标题</h1>
    <p>这是一段足够长的正文内容，用于验证 trafilatura 提取是否工作。
    个人知识库的收集层需要把散落的信息统一管理起来，再交给 AI 提炼。</p>
    <p>第二段继续补充内容，确保提取器认为这是正文而不是导航噪音。</p>
    </article></body></html>"""
    transport = httpx.MockTransport(lambda req: httpx.Response(200, text=html))
    with httpx.Client(transport=transport) as http_client:
        result = fetch_url(
            "https://example.com/post",
            client=http_client,
            resolver=lambda host: ["93.184.216.34"],
        )
    assert result.ok
    assert result.title == "测试标题"
    assert "知识库" in result.content


def test_fetch_failure_degrades():
    def boom(req):
        raise httpx.ConnectError("boom", request=req)

    transport = httpx.MockTransport(boom)
    with httpx.Client(transport=transport) as http_client:
        result = fetch_url(
            "https://x.com/sama/status/1",
            client=http_client,
            resolver=lambda host: ["93.184.216.34"],
        )
    assert not result.ok
    assert result.source_type == "x_post"
    assert result.author == "sama"
    assert "已只保存链接" in result.error


def test_db_dedup_direct(tmp_path):
    db = InboxDB(tmp_path / "d.db")
    _, created1 = db.add_item(title="标题", content="相同正文")
    _, created2 = db.add_item(title="另一个标题", content="相同正文")
    assert created1 and not created2
    assert db.counts()["all"] == 1
    db.close()
