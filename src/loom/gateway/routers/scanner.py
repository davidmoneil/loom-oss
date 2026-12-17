"""Prompt-scanner management routes: /api/scanner/*."""

from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from loom.gateway.schemas import (
    ScannerRuleUpdateResponse,
    ScannerRulesResponse,
    ScannerStatsResponse,
)


def build_router(state: Callable[[], Any]) -> APIRouter:
    router = APIRouter()

    @router.get(
        "/api/scanner/rules",
        response_model=ScannerRulesResponse,
        tags=["observability"],
        summary="List prompt-scanner rules and skip config",
    )
    async def api_scanner_rules():
        gw = state()
        if gw.scanner is None:
            return {"enabled": False, "rules": [], "skip_config": {}}
        return {
            "enabled": gw.scanner.enabled,
            "rules": gw.scanner.rules_summary(),
            "skip_config": gw.scanner.skip_config(),
        }

    @router.put(
        "/api/scanner/rules/{name}",
        response_model=ScannerRuleUpdateResponse,
        tags=["observability"],
        summary="Update a single prompt-scanner rule",
    )
    async def api_scanner_update_rule(name: str, request: Request):
        gw = state()
        if gw.scanner is None:
            return JSONResponse({"error": "scanner not available"}, status_code=503)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        allowed = {"enabled", "action", "mask_format", "streaming_mode"}
        updates = {k: v for k, v in body.items() if k in allowed}
        if not updates:
            return JSONResponse({"error": "no valid fields"}, status_code=400)
        if gw.scanner.update_rule(name, updates):
            return {"status": "updated", "rule": name, "updates": updates}
        return JSONResponse({"error": f"rule '{name}' not found"}, status_code=404)

    @router.get(
        "/api/scanner/stats",
        response_model=ScannerStatsResponse,
        tags=["observability"],
        summary="Prompt-scanner hit/detection counters",
    )
    async def api_scanner_stats():
        gw = state()
        if gw.scanner is None:
            return {"enabled": False, "total_scans": 0, "total_detections": 0, "by_rule": {}}
        return {"enabled": gw.scanner.enabled, **gw.scanner.stats()}

    return router
