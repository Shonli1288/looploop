"""Looploop 应用入口。

三层闭环：收集（inbox）→ 提炼（cognition）→ 应用回流（usage + feedback）。
第 1 周实现收集层：收集箱页面、链接抓取、文件导入、去重、标签、搜索筛选。
"""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from looploop import __version__
from looploop.ai_tag import ai_configured, suggest_tags
from looploop.db import InboxDB, parse_tags
from looploop.fetch import FetchResult, fetch_url, is_single_url

_HERE = Path(__file__).parent
templates = Jinja2Templates(directory=str(_HERE / "templates"))
_URL_IN_TEXT = re.compile(r"https?://[^\s]+", re.IGNORECASE)


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def _file_title(filename: str, content: str) -> str:
    for line in content.splitlines():
        line = line.strip()
        if line.startswith("#"):
            return line.lstrip("#").strip()[:80] or Path(filename).stem
        if line:
            return line[:80] if len(line) <= 80 else Path(filename).stem
    return Path(filename).stem


def create_app(db_path=None, fetcher=fetch_url) -> FastAPI:
    app = FastAPI(title="Looploop 知环", version=__version__)
    db = InboxDB(db_path)
    app.state.db = db
    app.mount("/static", StaticFiles(directory=str(_HERE / "static")), name="static")

    def render_items(request: Request, message: str = "", **filters) -> HTMLResponse:
        items = db.list_items(**filters)
        return templates.TemplateResponse(
            request, "_items.html", {"items": items, "message": message}
        )

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, q: str = "", status: str = "", tag: str = ""):
        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "items": db.list_items(query=q, status=status, tag=tag),
                "message": "",
                "q": q,
                "status": status,
                "tag": tag,
                "all_tags": db.all_tags(),
                "counts": db.counts(),
                "ai_on": ai_configured(),
            },
        )

    @app.get("/items", response_class=HTMLResponse)
    def items_partial(request: Request, q: str = "", status: str = "", tag: str = ""):
        return render_items(request, query=q, status=status, tag=tag)

    @app.post("/items")
    def create_item(request: Request, text: str = Form(...), tags: str = Form("")):
        text = text.strip()
        manual_tags = parse_tags(tags)
        message = ""
        if is_single_url(text):
            result: FetchResult = fetcher(text)
            title, content = result.title, result.content
            source_type, author = result.source_type, result.author
            source_url = text
            if not result.ok:
                message = result.error
        else:
            found = _URL_IN_TEXT.search(text)
            source_type, author = "note", None
            source_url = found.group(0) if found else None
            title = text.splitlines()[0][:80]
            content = text
        all_tags = manual_tags + [t for t in suggest_tags(title, content) if t not in manual_tags]
        item, created = db.add_item(
            source_type=source_type,
            source_url=source_url,
            author=author,
            title=title,
            content=content,
            tags=all_tags,
        )
        if not created:
            message = f"这条已经收集过了：「{item['title']}」，没有重复入库。"
        elif not message:
            message = "已收集 ✓"
        if _is_htmx(request):
            return render_items(request, message=message)
        return RedirectResponse("/", status_code=303)

    @app.post("/import")
    async def import_files(
        request: Request,
        files: list[UploadFile] = File(...),  # noqa: B008 FastAPI 惯用法
    ):
        created = skipped = failed = 0
        for upload in files:
            name = upload.filename or "未命名"
            if Path(name).suffix.lower() not in (".md", ".markdown", ".txt"):
                failed += 1
                continue
            try:
                raw = await upload.read()
                content = raw.decode("utf-8", errors="replace").strip()
            except Exception:  # noqa: BLE001 单文件失败不阻断批量导入
                failed += 1
                continue
            if not content:
                failed += 1
                continue
            title = _file_title(name, content)
            _, was_created = db.add_item(
                source_type="file",
                title=title,
                content=content,
                tags=suggest_tags(title, content),
            )
            created += int(was_created)
            skipped += int(not was_created)
        message = f"导入完成：新增 {created} 条"
        if skipped:
            message += f"，跳过重复 {skipped} 条"
        if failed:
            message += f"，失败/不支持 {failed} 个文件"
        message += "。"
        if _is_htmx(request):
            return render_items(request, message=message)
        return RedirectResponse("/", status_code=303)

    @app.post("/items/{item_id}/archive", response_class=HTMLResponse)
    def archive(request: Request, item_id: int):
        item = db.set_status(item_id, "archived")
        return templates.TemplateResponse(request, "_item.html", {"item": item})

    @app.post("/items/{item_id}/restore", response_class=HTMLResponse)
    def restore(request: Request, item_id: int):
        item = db.set_status(item_id, "pending")
        return templates.TemplateResponse(request, "_item.html", {"item": item})

    @app.post("/items/{item_id}/delete", response_class=HTMLResponse)
    def delete(item_id: int):
        db.delete_item(item_id)
        return HTMLResponse("")

    return app


app = create_app()
