import logging
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, Depends, FastAPI, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_fastapi_instrumentator import Instrumentator

from app.clients.whatsapp_client import whatsapp_client
from app.config import Environment, embedding_settings, llm_settings, settings
from app.database.engine import db_engine, init_db
from app.models.alert_models import GrafanaNotification
from app.monitoring import metrics  # noqa: F401 - registers metrics on import
from app.redis.engine import disconnect_redis, init_redis
from app.security import (
    alert_secret_required,
    flows_signature_required,
    signature_required,
)
from app.services.alert_service import notify_admins
from app.services.flows.flow_service import flow_client
from app.services.request_service import handle_request

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        # Initialize database during startup
        await init_db()
        logger.info("Database initialized successfully ✅")

        # Only initialize Redis in production
        if settings.environment in (Environment.PRODUCTION, Environment.STAGING):
            await init_redis()
            logger.info("Redis initialized successfully ✅")
        else:
            logger.info("Redis initialization skipped (not production/staging)")

        # CHECK if we starting with a mock whatsapp
        if settings.mock_whatsapp:
            logger.warning("Starting with mock whatsapp enabled ⚠️")
        else:
            logger.info("Starting with mock whatsapp disabled")

        if (
            settings.environment == Environment.PRODUCTION
            and not settings.admin_alert_recipients
        ):
            logger.warning("ADMIN_ALERT_NUMBERS is empty: no error alerts will be sent")

        logger.info(f"Using LLM Provider: {llm_settings.provider.value} 🦙")
        logger.info(f" and Embedding Provider: {embedding_settings.provider.value} 🧩")
        logger.info("Application startup completed ✅ 🦒")
        yield
    except Exception as e:
        logger.error(f"Error during startup: {e} ❌")
        raise
    finally:
        await db_engine.dispose()
        logger.info("Database connections closed 🔒")

        if settings.environment in (Environment.PRODUCTION, Environment.STAGING):
            await disconnect_redis()


# Create a FastAPI application instance
app = FastAPI(lifespan=lifespan)

Instrumentator().instrument(app).expose(app)  # adds /metrics

logger.info("FastAPI app initialized successfully ✅")


@app.get("/webhooks")
async def webhook_get(request: Request) -> Response:
    logger.debug("webhook_get is being called")
    return whatsapp_client.verify(request)


@app.post("/webhooks", dependencies=[Depends(signature_required)])
async def webhook_post(request: Request) -> JSONResponse:
    logger.debug("webhook_post is being called")
    return await handle_request(request)


@app.post("/devhooks")
async def devhooks_post(request: Request) -> JSONResponse:
    logger.debug("devhooks_post is being called")

    if not settings.mock_whatsapp:
        logger.warning("mock whatsapp is disabled")
        return JSONResponse(content={"message": "mock whatsapp is disabled"})
    return await handle_request(request)


@app.post("/flows", dependencies=[Depends(flows_signature_required)])
async def handle_flows_webhook(
    request: Request, background_tasks: BackgroundTasks
) -> PlainTextResponse:
    logger.debug("flows webhook is being called")
    return await flow_client.handle_flow_request(request, background_tasks)


@app.post("/internal/alerts", dependencies=[Depends(alert_secret_required)])
async def grafana_alert(notification: GrafanaNotification) -> JSONResponse:
    if await notify_admins(notification):
        return JSONResponse(content={"status": "ok"})
    # An error status makes Grafana record the failure and try again.
    return JSONResponse(
        content={"status": "error", "message": "No admin could be notified"},
        status_code=502,
    )


@app.get("/health")
async def health_check() -> PlainTextResponse:
    return PlainTextResponse("OK")
