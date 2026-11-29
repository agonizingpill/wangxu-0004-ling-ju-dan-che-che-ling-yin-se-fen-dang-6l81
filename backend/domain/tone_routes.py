from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from core.access import allow
from core.db import transaction
from core.errors import DomainError
from domain import tone_runs

router = APIRouter(tags=["音色分档"])


class ToneRequest(BaseModel):
    reference: str = Field(min_length=3, max_length=32)
    production: str = Field(min_length=3, max_length=32)


@router.post("/tone-runs", status_code=202)
def submit(body: ToneRequest, actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return tone_runs.submit(conn, body.reference, body.production, actor["id"])


@router.get("/tone-runs/{run_id}")
def detail(run_id: int, _=Depends(allow())):
    with transaction() as conn:
        return tone_runs.describe(conn, run_id)


@router.post("/tone-runs/{run_id}/withdraw", status_code=200)
def withdraw(run_id: int, actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return tone_runs.cancel(conn, run_id, actor["id"])


@router.get("/tone-models")
def models(_=Depends(allow())):
    with transaction() as conn:
        rows = conn.execute(
            """SELECT tm.id, tm.reference_code, tm.fit_id, tm.created_at,
                      tf.fit_job_id, j.status AS fit_job_status
               FROM tone_models tm
               JOIN tone_fits tf ON tf.id=tm.fit_id
               JOIN jobs j ON j.id=tf.fit_job_id
               ORDER BY tm.id"""
        ).fetchall()
    return {"models": rows}


@router.get("/tone-models/{model_id}")
def model_detail(model_id: int, _=Depends(allow())):
    with transaction() as conn:
        row = conn.execute(
            """SELECT tm.id, tm.reference_code, tm.fit_id, tm.artifact, tm.created_at
               FROM tone_models tm WHERE tm.id=%s""",
            (model_id,),
        ).fetchone()
    if row is None:
        raise DomainError(404, "Tone model not found")
    return row
