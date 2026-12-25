"""Avatar / vendor assets (login required) and the PWA static files (public shell)."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

from oral_hub.assets import CORE_NAME, VENDOR
from oral_hub.routes.common import hub_of, require_login
from oral_hub.util import ApiError

router = APIRouter()
IMMUTABLE = "private, max-age=31536000, immutable"


@router.get("/healthz")
def healthz() -> Any:
    return {"ok": True}


STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


@router.api_route("/setup", methods=["GET", "HEAD"], include_in_schema=False)
def setup_page(request: Request) -> Any:
    """First run: the PWA's own setup page (its index.html; the app routes /setup to #/setup).
    The hub's minimal page is only a fallback for when no frontend build is deployed, so the owner
    can never be locked out of the first-run setup by a missing / broken ``webapp/dist``."""
    h = hub_of(request)
    if not h.password.setup_required:
        return RedirectResponse("/", status_code=303)
    index = h.webapp.file("index.html")
    if index is not None:
        return h.webapp.response(index, request.headers, cache="no-store")
    return FileResponse(STATIC_DIR / "setup.html", media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store"})


@router.api_route("/password", methods=["GET", "HEAD"], include_in_schema=False)
def password_page() -> Any:
    return FileResponse(STATIC_DIR / "setup.html", media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store"})


@router.api_route("/setup/account.js", methods=["GET", "HEAD"], include_in_schema=False)
def account_js() -> Any:
    return FileResponse(STATIC_DIR / "account.js", media_type="text/javascript; charset=utf-8",
                        headers={"Cache-Control": "no-cache"})


@router.api_route("/api/avatars/{character}/manifest.json", methods=["GET", "HEAD"], dependencies=[Depends(require_login)])
def avatar_manifest(character: str, request: Request) -> Any:
    m = hub_of(request).avatars.manifest(character)
    if m is None:
        raise ApiError(404, "avatar_unavailable", "这个角色的形象素材还没准备好，先用纯语音模式")
    if m.get("renderer") == "live2d" and isinstance(m.get("live2d"), dict):
        m["live2d"]["core_url"] = hub_of(request).avatars.vendor_url()
    return JSONResponse(m, headers={"Cache-Control": "private, no-cache", "Vary": "Cookie"})


def _asset_response(found: tuple[Path, str, str | None] | None) -> FileResponse:
    if found is None:
        raise ApiError(404, "not_found", "没有这个文件")
    path, media, enc = found
    headers = {"Cache-Control": IMMUTABLE, "Vary": "Cookie, Accept-Encoding"}
    if enc:
        headers["Content-Encoding"] = enc
    return FileResponse(path, media_type=media, headers=headers)


@router.api_route("/api/avatars/{character}/{version}/{path:path}", methods=["GET", "HEAD"], dependencies=[Depends(require_login)])
def avatar_file(character: str, version: str, path: str, request: Request) -> Any:
    if character == VENDOR:
        raise ApiError(404, "not_found", "没有这个文件")
    store = hub_of(request).avatars
    return _asset_response(store.resolve(character, version, path, request.headers.get("accept-encoding", "")))


@router.api_route("/api/vendor/{version}/{name}", methods=["GET", "HEAD"], dependencies=[Depends(require_login)])
def vendor_file(version: str, name: str, request: Request) -> Any:
    if name != CORE_NAME:
        raise ApiError(404, "not_found", "没有这个文件")
    store = hub_of(request).avatars
    return _asset_response(store.resolve(VENDOR, version, name, request.headers.get("accept-encoding", "")))


@router.api_route("/api/{rest:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
def api_not_found(rest: str) -> Any:
    raise ApiError(404, "not_found", "没有这个接口")


@router.api_route("/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
def static(path: str, request: Request) -> Any:
    files = hub_of(request).webapp
    target = files.file(path)
    if target is None:
        parts = PurePosixPath(path).parts
        if PurePosixPath(path).suffix or "\\" in path or any(p.startswith(".") for p in parts):
            # a missing asset (or a traversal attempt) is a real 404
            raise ApiError(404, "not_found", "没有这个文件")
        target = files.file("index.html")  # SPA fallback
        if target is None:
            raise ApiError(404, "not_found", "前端还没部署")
    return files.response(target, request.headers)
