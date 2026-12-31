"""Looploop 应用入口。

三层闭环：收集（inbox）→ 提炼（cognition）→ 应用回流（usage + feedback）。
当前为仓库骨架，功能按 docs/ROADMAP.md 的四周计划逐步落地。
"""

from fastapi import FastAPI

from looploop import __version__

app = FastAPI(title="Looploop 知环", version=__version__)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "version": __version__}
