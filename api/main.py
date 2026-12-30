"""AIOps Platform — REST API."""

from fastapi import Depends, FastAPI, Path

try:  # Docker and the host launcher both use api.main:app.
    from . import advisory, diagnosis, pipeline
    from .incidents import router as incidents_router
    from .otlp import router as otlp_router
    from .shadow import router as shadow_router, schedule_shadow
except ImportError:
    import advisory
    import diagnosis
    import pipeline
    from incidents import router as incidents_router
    from otlp import router as otlp_router
    from shadow import router as shadow_router, schedule_shadow

app = FastAPI(
    title="AIOps Platform",
    description="Application-agnostic AIOps platform API.",
    version="0.1.0",
)

app.include_router(otlp_router)
app.include_router(incidents_router)
app.include_router(shadow_router)
app.include_router(pipeline.router)


@app.get("/incidents/{incident_id}/diagnosis", dependencies=[Depends(schedule_shadow)])
def incident_diagnosis(incident_id: int = Path(ge=1, le=2147483647), include_advisory: bool = False):
    """Read the original diagnosis and optionally its recorded ML assessment."""
    report = diagnosis.diagnosis(incident_id)
    if include_advisory:
        report["advisory"] = advisory.lookup(report["incident"])
    return report


@app.get("/health")
async def health():
    """Liveness check. Returns 200 if the API process is running."""
    return {"status": "healthy"}
