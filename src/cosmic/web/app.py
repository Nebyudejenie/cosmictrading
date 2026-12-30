"""FastAPI application factory."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

from cosmic import __version__
from cosmic.core.clock import Clock, SystemClock
from cosmic.core.config import DEV_ENVIRONMENTS, Settings
from cosmic.core.redaction import SECRETS
from cosmic.db.engine import Database
from cosmic.trading import queries
from cosmic.trading.services import TradingServices
from cosmic.web.errors import install_error_handlers
from cosmic.web.filters import register_filters
from cosmic.web.routes import (
    ai,
    api,
    auth,
    autopsy,
    autotrader,
    bridge,
    brokers,
    gold,
    gold_sim,
    health,
    library,
    manual,
    market,
    monitor,
    portal,
    rehearsal,
    research,
    system_health,
    trading,
)
from cosmic.web.security import (
    BridgeOnlyMiddleware,
    https_redirect_middleware,
    security_headers_middleware,
)
from cosmic.web.state import STATIC_DIR, TEMPLATES_DIR, AppState, static_version


def create_app(
    settings: Settings, *, db: Database | None = None, clock: Clock | None = None
) -> FastAPI:
    SECRETS.register(settings.secret_values())
    database = db or Database.from_settings(settings)
    owns_db = db is None

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if owns_db:
                await database.dispose()

    dev = settings.env in DEV_ENVIRONMENTS
    app = FastAPI(
        title="COSMICTRADING QUANT",
        version=__version__,
        lifespan=lifespan,
        docs_url="/api/docs" if dev else None,
        redoc_url=None,
        openapi_url="/api/openapi.json" if dev else None,
    )
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.autoescape = True
    register_filters(templates.env)
    asset_version = static_version()
    templates.env.globals["asset_version"] = asset_version
    app.state.cosmic = AppState(
        settings=settings, db=database, clock=clock or SystemClock(), templates=templates
    )
    app.state.trading = TradingServices.build(database, app.state.cosmic.clock, settings)

    async def authority_banner(request: Request) -> dict[str, object]:
        async with database.connect() as conn:
            return await queries.authority_banner(conn)

    app.state.authority_banner = authority_banner
    if settings.cookie_secure:  # never serve the portal over plain HTTP behind the edge
        app.middleware("http")(https_redirect_middleware())
    app.middleware("http")(
        security_headers_middleware(hsts=settings.cookie_secure, asset_version=asset_version)
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_hosts)
    if settings.bridge_only_peers:  # outermost: decided before anything else is looked at
        app.add_middleware(BridgeOnlyMiddleware, peers=frozenset(settings.bridge_only_peers))
    install_error_handlers(app)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(health.router)
    app.include_router(system_health.router)
    app.include_router(auth.router)
    app.include_router(portal.router)
    app.include_router(market.router)
    app.include_router(trading.router)
    app.include_router(autotrader.router)
    app.include_router(gold.router)
    app.include_router(gold_sim.router)
    app.include_router(autopsy.router)
    app.include_router(monitor.router)
    app.include_router(manual.router)
    app.include_router(rehearsal.router)
    app.include_router(api.router)
    app.include_router(ai.router)
    app.include_router(research.router)
    app.include_router(library.router)
    app.include_router(bridge.router)
    app.include_router(brokers.router)
    return app
