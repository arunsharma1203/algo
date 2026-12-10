"""Only this new module's paper actions. GET is side-effect free."""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, StrictBool

from app.analytics.iron_condor.service import get_service, scheduled_paper_cycle

router = APIRouter(prefix="/api/iron-condor", tags=["Iron Condor Paper Sniffer"])


class PaperSettings(BaseModel):
    entries_enabled: StrictBool

    class Config:
        extra = "forbid"


@router.get("/status")
def status():
    try:
        return get_service().status()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Iron Condor ledger unavailable: {exc}") from exc


@router.post("/scan")
def scan():
    try:
        return get_service().cycle()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Iron Condor paper cycle failed: {exc}") from exc


@router.post("/settings")
def settings(payload: PaperSettings):
    try:
        get_service().ledger.set_entries_enabled(payload.entries_enabled)
        return get_service().status()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Iron Condor settings failed: {exc}") from exc


def register_paper_job(scheduler):
    """Use the existing scheduler; do not start another process or thread."""
    from app.data.database import is_testing_environment
    import os
    if is_testing_environment() or os.environ.get("SUPPRESS_SCHEDULER") == "true":
        return
    scheduler.add_job(scheduled_paper_cycle, "interval", seconds=5,
                      id="isolated_iron_condor_paper", replace_existing=True,
                      max_instances=1, coalesce=True, misfire_grace_time=5)
