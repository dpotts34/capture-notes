from __future__ import annotations

from pathlib import Path

from aiohttp import web

from .config import Config

STATIC = Path(__file__).with_name("static")


def add_capture_routes(app: web.Application, config: Config) -> None:
    async def index(_request: web.Request) -> web.Response:
        # The Proposals link is added by capture.js when the proposals API answers.
        return web.Response(
            text=(STATIC / "index.html").read_text(encoding="utf-8"),
            content_type="text/html",
            headers={"Cache-Control": "no-cache"},
        )

    async def asset(request: web.Request) -> web.FileResponse:
        name = request.path.removeprefix("/")
        headers = None
        if name == "manifest.webmanifest":
            headers = {
                "Cache-Control": "no-cache",
                "Content-Type": "application/manifest+json",
            }
        elif name == "service-worker.js":
            headers = {"Cache-Control": "no-cache"}
        return web.FileResponse(STATIC / name, headers=headers)

    async def settings(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "retention_days": config.capture_retention_days,
                "web_push": config.web_push_enabled,
                "session_link_schemes": list(config.session_link_schemes),
            }
        )

    app.router.add_get("/", index)
    for name in (
        "capture.css",
        "capture.js",
        "push-target.js",
        "manifest.webmanifest",
        "service-worker.js",
        "capture-icon.svg",
    ):
        app.router.add_get(f"/{name}", asset)
    app.router.add_get("/capture-settings.json", settings)
