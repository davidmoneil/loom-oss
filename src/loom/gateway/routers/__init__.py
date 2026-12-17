"""Domain routers split out of app.py (AIProjects-fon9).

Pattern (decided 2026-12-17):
- Each module exposes ``build_router(state) -> APIRouter`` where ``state`` is
  the zero-argument getter create_app() already uses (returns the live
  GatewayState). Handlers call ``state()`` per request, exactly as before.
- Helpers used by more than one router live in ``routers/_shared.py``.
- create_app() includes routers in the original route order, because order
  decides which handler wins for overlapping paths.
- tests/test_route_contract.py must pass unchanged after every move.
"""
