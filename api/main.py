import os
import threading
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from api import jobs, logs, metrics, storage
from api.db import SessionLocal, engine
from api.routes import router
from api.security import hash_password
from api.settings import get_settings
from api.tables import User

_admin_ready = False


def ensure_admin() -> None:
    """Creates the first user from ADMIN_EMAIL / ADMIN_PASSWORD if it doesn't exist yet."""
    global _admin_ready
    s = get_settings()
    if s.admin_email and s.admin_password:
        email = s.admin_email.strip().lower()
        with SessionLocal() as db:
            if db.scalar(select(User).where(User.email == email)) is None:
                db.add(User(email=email, password_hash=hash_password(s.admin_password),
                            role="admin"))
                try:
                    db.commit()
                    logs.log("admin_created")
                except IntegrityError:  # another replica created it first
                    db.rollback()
    _admin_ready = True


def retention_loop(stop: threading.Event) -> None:
    while True:
        try:
            n = storage.purge(get_settings().retention_days)
            if n:
                logs.log("uploads_purged", count=n, retention_days=get_settings().retention_days)
        except Exception:  # never let a disk hiccup kill the thread
            logs.log("uploads_purge_failed", 30, exc_info=True)
        if stop.wait(3600):
            return


@asynccontextmanager
async def lifespan(app: FastAPI):
    logs.setup()
    get_settings().check_api()  # fail fast on bad config
    version = os.environ.get("APP_VERSION", "dev")
    logs.log("app_started", version=version)
    metrics.APP_INFO.labels(version=version).set(1)
    metrics.register_queue_depth(jobs.QUEUE, lambda: get_settings().redis_url)
    engine()
    try:
        ensure_admin()
    except Exception:  # tables missing until migrations run; /readyz retries it
        logs.log("admin_seed_deferred")
    stop = threading.Event()
    threading.Thread(target=retention_loop, args=(stop,), daemon=True, name="retention").start()
    yield
    stop.set()


app = FastAPI(title="GSTR-2B Reconciler", lifespan=lifespan)
app.include_router(router)


@app.middleware("http")
async def request_context(request: Request, call_next):
    rid = request.headers.get("x-request-id") or uuid.uuid4().hex
    token = logs.request_id.set(rid)
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        logs.log("request_failed", 40, exc_info=True, method=request.method,
                 path=request.url.path)
        response = JSONResponse({"detail": "internal error", "request_id": rid}, 500)
    elapsed = time.perf_counter() - started
    # The route template (/api/v1/runs/{run_id}), never the raw path: one series per run id
    # would blow up Prometheus
    path = getattr(request.scope.get("route"), "path", "unmatched")
    metrics.HTTP_REQUESTS.labels(method=request.method, route=path,
                                 status=str(response.status_code)).inc()
    metrics.HTTP_DURATION.labels(route=path).observe(elapsed)
    if request.url.path not in ("/healthz", "/readyz", "/metrics"):  # would flood the logs
        logs.log("request", method=request.method, path=path,
                 status_code=response.status_code, duration_ms=round(elapsed * 1000, 1))
    response.headers["x-request-id"] = rid
    logs.request_id.reset(token)
    return response


@app.get("/metrics", include_in_schema=False)
def prometheus_metrics():
    # At the root, not under /api: the ingress only forwards /api, so this stays in-cluster
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/readyz")
def readyz():
    checks = {}
    try:
        with engine().connect() as c:
            c.execute(text("SELECT 1 FROM users LIMIT 1"))  # also proves migrations ran
        if not _admin_ready:  # on a fresh cluster the api can start before the migrations Job
            ensure_admin()
        checks["db"] = "ok"
    except Exception as e:
        checks["db"] = type(e).__name__
    url = get_settings().redis_url
    if url:
        try:
            from redis import Redis

            Redis.from_url(url, socket_timeout=2).ping()
            checks["redis"] = "ok"
        except Exception as e:
            checks["redis"] = type(e).__name__
    ok = all(v == "ok" for v in checks.values())
    return JSONResponse({"ok": ok, **checks}, status_code=200 if ok else 503)
