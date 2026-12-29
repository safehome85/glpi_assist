"""Раздача моста: bridge.js и манифест (без токена — same-origin через плагин GLPI)."""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse

BRIDGE_STATIC_DIR = Path(__file__).resolve().parent / "static"

router = APIRouter()


def _manifest(request) -> dict:
    from assist import __version__
    from assist.features import manifest as build_manifest
    from assist.settings import ASSISTANT_TOKEN, PANEL_CONF_THRESHOLD, PANEL_TOP_N

    m = build_manifest(ASSISTANT_TOKEN, __version__)
    m["panel"] = {"top_n": PANEL_TOP_N, "conf_threshold": PANEL_CONF_THRESHOLD}
    from assist import settings as st

    if st.CACHE_UNSURE:  # этап 4: режим выбора (старые поля не меняются; при выключенном флаге манифест как прежде)
        m["panel"]["choice_threshold"] = st.CHOICE_THRESHOLD
        m["panel"]["choice_max"] = st.CHOICE_MAX
    return m


@router.get("/bridge.js")
def bridge_js():
    path = BRIDGE_STATIC_DIR / "bridge.js"
    if not path.exists():
        return JSONResponse({"error": "bridge.js не найден"}, status_code=404)
    return FileResponse(
        str(path), media_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/bridge-manifest.json")
def bridge_manifest(request: Request):
    from assist.settings import TRUSTED_PROXY_IPS

    if TRUSTED_PROXY_IPS:
        client_host = (request.client.host if request.client else "") or ""
        if client_host not in TRUSTED_PROXY_IPS:
            return JSONResponse({"error": "forbidden"}, status_code=403)
    return JSONResponse(_manifest(request), headers={"Cache-Control": "no-cache"})
