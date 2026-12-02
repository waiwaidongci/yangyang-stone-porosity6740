from fastapi import FastAPI

from src.domain.contract import TITLE, WORKFLOW
from src.errors import configure_errors
from src.lifecycle import lifespan
from src.middleware import limit_body, request_context
from src.routes import auth, datasets, ops, reviews, runs, withdrawals


app = FastAPI(title=TITLE, description=WORKFLOW, version="1.1.0", lifespan=lifespan, docs_url=None, redoc_url=None)
configure_errors(app)
app.middleware("http")(limit_body)
app.middleware("http")(request_context)
app.include_router(ops.router)
# Withdrawal routes declare full /api paths and include literal aliases under
# /stone-coupon-probes, so register them before the parameterized batch router.
app.include_router(withdrawals.router)
for router in (auth.router, datasets.router, runs.router, reviews.router):
    app.include_router(router, prefix="/api")
