from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from typing import TypedDict

import structlog
from fastapi import FastAPI
from mcp.server.mcpserver import MCPServer
from starlette.types import Scope

from api import (
  jobs,  # noqa: F401
  rate_limit,
)
from api.api import router as api_router
from api.auth.proxy_csp import ProxyCspMiddleware
from api.auth.session_gate import SessionGateCookieMiddleware, SessionGateRefusal, session_gate_refusal_handler
from api.common.analytics.request_errors import PostHogRequestErrorMiddleware
from api.common.db.postgres import AsyncEngine, AsyncSessionMaker, Engine, create_async_sessionmaker
from api.common.init import ensure_initialized
from api.cors import CORSConfig, CORSMatcherMiddleware
from api.exception_handlers import add_exception_handlers
from api.health import router as health_router
from api.idempotency import IdempotencyMiddleware
from api.logging import Logger
from api.logging import configure as configure_logging
from api.mcp.server import build_routes as build_mcp_routes
from api.mcp.server import build_server as build_mcp_server
from api.middlewares import BodySizeLimitMiddleware, FlushEnqueuedWorkerJobsMiddleware, RequestContextMiddleware
from api.openapi import OPENAPI_PARAMETERS, set_openapi_generator
from api.postgres import AsyncSessionMiddleware, create_async_engine, create_sync_engine
from api.redis import Redis, create_redis
from api.sentry import configure_sentry
from api.settings import Environment, settings

log: Logger = structlog.get_logger()


# Response headers the web app reads cross-origin: useErrorToast shows X-Request-Id as "Felreferens" for any error
# response, as Accounted's same-origin routes (withRouteContext) did, and openApiFile (lib/bookkeeping/api-file.ts)
# saves or opens a file route's body as its Content-Disposition says, as Accounted's same-origin links did.
# The X-Invoice-* headers are the invoice editor's live PDF preview meta (POST /invoices/preview-pdf), read by the web
# app's readPdfPreviewMeta. X-Active-Company-Id names the company a route acted on, which the web app's cross-tab
# company guard (CompanyTabSync) compares with the tab's. A cross-origin response hides every header not listed here.
CORS_EXPOSE_HEADERS = [
  "X-Request-Id",
  "X-Active-Company-Id",
  "Content-Disposition",
  "X-Invoice-Page-Count",
  "X-Invoice-Qr",
  "X-Invoice-Missing",
  "X-Invoice-Exchange-Rate",
  "X-Invoice-Exchange-Rate-Date",
]


def configure_cors(app: FastAPI) -> None:
  configs: list[CORSConfig] = []

  if settings.CORS_ORIGINS:

    def frontend_matcher(origin: str, scope: Scope) -> bool:
      return origin in settings.CORS_ORIGINS

    frontend_config = CORSConfig(
      frontend_matcher,
      allow_origins=[str(origin) for origin in settings.CORS_ORIGINS],
      allow_credentials=True,
      allow_methods=["*"],
      allow_headers=["*"],
      expose_headers=CORS_EXPOSE_HEADERS,
    )
    configs.append(frontend_config)

  # Only allow wildcard CORS in development for API testing
  # In production, only configured CORS_ORIGINS are allowed
  if settings.is_development():
    api_config = CORSConfig(
      lambda origin, scope: True,
      allow_origins=["*"],
      allow_credentials=False,
      allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
      # X-Tab-Company-Id labels every request of a signed-in tab, so without it no page works from another dev port.
      allow_headers=["Authorization", "Content-Type", "X-Tab-Company-Id"],
      expose_headers=CORS_EXPOSE_HEADERS,
    )
    configs.append(api_config)

  app.add_middleware(CORSMatcherMiddleware, configs=configs)


class State(TypedDict):
  async_engine: AsyncEngine
  async_sessionmaker: AsyncSessionMaker
  sync_engine: Engine
  redis: Redis


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[State]:
  log.info("Starting Fortknox API")

  async_engine = create_async_engine("app")
  async_sessionmaker = create_async_sessionmaker(async_engine)

  sync_engine = create_sync_engine("app")

  redis = create_redis("app")

  log.info("Fortknox API started")
  if settings.ENV == Environment.production and not settings.AUTH0_CLIENT_IDS:
    log.warning("AUTH0_CLIENT_IDS is empty: the web API accepts tokens from any application in the Auth0 tenant")

  mcp_server: MCPServer | None = app.state.mcp_server
  async with mcp_server.session_manager.run() if mcp_server else nullcontext():
    yield {
      "async_engine": async_engine,
      "async_sessionmaker": async_sessionmaker,
      "sync_engine": sync_engine,
      "redis": redis,
    }

  await redis.close(True)
  await rate_limit.dispose_redis()
  await async_engine.dispose()
  sync_engine.dispose()

  log.info("Fortknox API stopped")


def create_app() -> FastAPI:
  app = FastAPI(lifespan=lifespan, **OPENAPI_PARAMETERS)

  # Starlette runs the last-added middleware first.
  if not settings.is_testing():
    # Innermost: it stores a response only once the endpoint has committed, and
    # never sees requests the rate limiter turned away.
    app.add_middleware(IdempotencyMiddleware)
    app.add_middleware(rate_limit.get_middleware)
    app.add_middleware(FlushEnqueuedWorkerJobsMiddleware)
    app.add_middleware(AsyncSessionMiddleware)

  configure_cors(app)
  # Captures exceptions that escape a route to PostHog Error Tracking (no-op unless analytics is enabled).
  app.add_middleware(PostHogRequestErrorMiddleware)
  # The passing session gate's cookie writes, on the route's response whatever built it.
  app.add_middleware(SessionGateCookieMiddleware)
  app.add_middleware(RequestContextMiddleware)
  # Outside every middleware that reads a body, so nothing has read one before it is limited.
  app.add_middleware(BodySizeLimitMiddleware)
  # Outermost: the per-request nonce CSP of Accounted's edge proxy, on every response of a path the proxy owned,
  # BodySizeLimitMiddleware's own 413 included (it reads no body).
  app.add_middleware(ProxyCspMiddleware)
  add_exception_handlers(app)
  app.add_exception_handler(SessionGateRefusal, session_gate_refusal_handler)

  app.include_router(health_router)
  app.include_router(api_router)

  app.state.mcp_server = None
  if settings.AUTH0_DOMAIN:
    app.state.mcp_server = build_mcp_server()
    app.router.routes.extend(build_mcp_routes(app.state.mcp_server))
  else:
    log.warning("MCP server disabled: AUTH0_DOMAIN is not set")

  return app


configure_sentry()
configure_logging()
ensure_initialized()

app = create_app()
set_openapi_generator(app)
