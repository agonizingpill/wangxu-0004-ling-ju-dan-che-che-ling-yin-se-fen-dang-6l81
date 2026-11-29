from psycopg.types.json import Jsonb

from core.errors import DomainError
from core.jobs import enqueue
from domain.intake_service import batch_by_code
from domain.kmeans_model import classify_with_artifact, fit_model
from domain.measurements import paired

FIT_JOB = "fit-reference-tone-model"
GRADE_JOB = "assign-bell-tone-bands"
# 兼容旧引用。
JOB = GRADE_JOB

WAITING = "waiting"
CANCELLED = "cancelled"
GRADED = "graded"
FAILED = "failed"


def _validate_pair(conn, reference, production):
    ref, live = (batch_by_code(conn, code) for code in (reference, production))
    if (ref["lane"], live["lane"], ref["state"], live["state"]) != (
        "reference", "production", "sealed", "sealed",
    ):
        raise DomainError(409, "A sealed reference batch and a sealed production batch are required")
    return ref, live


def _get_or_create_fit(conn, reference, actor):
    """同一参考批只开一份拟合单；已存在则复用，不重复拟合。"""
    fit = conn.execute(
        "SELECT * FROM tone_fits WHERE reference_code=%s FOR UPDATE", (reference,)
    ).fetchone()
    if fit is not None:
        return fit, False
    job = enqueue(conn, FIT_JOB, {"reference_code": reference})
    fit = conn.execute(
        """INSERT INTO tone_fits(reference_code, fit_job_id)
           VALUES (%s,%s) RETURNING *""",
        (reference, job["id"]),
    ).fetchone()
    return fit, True


def submit(conn, reference, production, actor):
    _validate_pair(conn, reference, production)
    existing = conn.execute(
        "SELECT * FROM tone_runs WHERE reference_code=%s AND production_code=%s",
        (reference, production),
    ).fetchone()
    if existing is not None:
        if existing["status"] == CANCELLED:
            raise DomainError(409, "The grading request for this batch was withdrawn")
        return {"run": existing, "reused_fit": True}

    fit, created = _get_or_create_fit(conn, reference, actor)
    run = conn.execute(
        """INSERT INTO tone_runs(reference_code, production_code, fit_id, requested_by)
           VALUES (%s,%s,%s,%s) RETURNING *""",
        (reference, production, fit["id"], actor),
    ).fetchone()
    # 模型已存好：后来的单直接用这份模型排推断任务，不必等下一轮拟合。
    if fit["model_id"] is not None:
        job = enqueue(
            conn, GRADE_JOB,
            {"run_id": run["id"], "reference_code": reference,
             "production_code": production, "model_id": fit["model_id"]},
        )
        run = conn.execute(
            "UPDATE tone_runs SET grade_job_id=%s, model_id=%s WHERE id=%s RETURNING *",
            (job["id"], fit["model_id"], run["id"]),
        ).fetchone()
    return {"run": run, "reused_fit": not created}


def cancel(conn, run_id, actor):
    run = conn.execute("SELECT * FROM tone_runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone()
    if run is None:
        raise DomainError(404, "Tone run not found")
    if run["status"] != WAITING:
        raise DomainError(409, f"Only a waiting tone run can be withdrawn; current status is {run['status']}")
    run = conn.execute(
        """UPDATE tone_runs SET status='cancelled', completed_at=now()
           WHERE id=%s RETURNING *""",
        (run_id,),
    ).fetchone()
    return {"run": run}


def describe(conn, run_id):
    run = conn.execute(
        """SELECT tr.*, tf.fit_job_id, tf.model_id AS fit_model_id,
                  js.status AS fit_job_status, js.result AS fit_job_result, js.error AS fit_job_error,
                  jg.status AS grade_job_status, jg.result AS grade_job_result, jg.error AS grade_job_error
           FROM tone_runs tr
           JOIN tone_fits tf ON tf.id=tr.fit_id
           JOIN jobs js ON js.id=tf.fit_job_id
           LEFT JOIN jobs jg ON jg.id=tr.grade_job_id
           WHERE tr.id=%s""",
        (run_id,),
    ).fetchone()
    if run is None:
        raise DomainError(404, "Tone run not found")
    grades = []
    if run["status"] == GRADED:
        grades = conn.execute(
            "SELECT * FROM tone_grades WHERE run_id=%s ORDER BY serial", (run_id,)
        ).fetchall()
    model = None
    if run["model_id"] is not None:
        model = conn.execute(
            "SELECT id, reference_code, fit_id, created_at FROM tone_models WHERE id=%s",
            (run["model_id"],),
        ).fetchone()
    return {"run": run, "model": model, "grades": grades}


def _waiting_runs(conn, fit_id):
    # 只挑选没有在办分档任务的等档单：任务缺失或上次分档失败，避免重复建单。
    return conn.execute(
        """SELECT tr.id, tr.production_code FROM tone_runs tr
           LEFT JOIN jobs j ON j.id=tr.grade_job_id
           WHERE tr.fit_id=%s AND tr.status='waiting'
             AND (tr.grade_job_id IS NULL OR j.status='failed')
           ORDER BY tr.id""",
        (fit_id,),
    ).fetchall()


def execute_fit(conn, payload):
    reference = payload["reference_code"]
    fit = conn.execute(
        "SELECT * FROM tone_fits WHERE reference_code=%s FOR UPDATE", (reference,)
    ).fetchone()
    if fit is None:
        raise DomainError(404, "Tone fit not found")

    # 模型已存好（重跑/补偿场景）：直接为仍在等档的单补办分档。
    if fit["model_id"] is not None:
        enqueued = _enqueue_grading(conn, fit)
        return {"reference_code": reference, "model_id": fit["model_id"],
                "reused": True, "grading_jobs_enqueued": enqueued}

    ref_rows = paired(conn, reference)
    if len(ref_rows) < 9:
        raise DomainError(409, "The reference batch needs at least nine paired recordings")
    distinct = {(r["pitch_hz"], r["sustain_ms"], r["drop_db"]) for r in ref_rows}
    if len(distinct) < 3:
        raise DomainError(409, "The reference batch must cover three distinct tone signatures")

    artifact = fit_model(ref_rows)
    model = conn.execute(
        """INSERT INTO tone_models(reference_code, fit_id, artifact)
           VALUES (%s,%s,%s) RETURNING id""",
        (reference, fit["id"], Jsonb(artifact)),
    ).fetchone()
    conn.execute("UPDATE tone_fits SET model_id=%s WHERE id=%s", (model["id"], fit["id"]))
    enqueued = _enqueue_grading(conn, {**fit, "model_id": model["id"]})
    return {"reference_code": reference, "model_id": model["id"],
            "reused": False, "reference_count": artifact["reference_count"],
            "inertia": artifact["inertia"], "centroids": artifact["centroids"],
            "grading_jobs_enqueued": enqueued}


def _enqueue_grading(conn, fit):
    """拟合完成后，为该参考批下所有仍在等档的单各开一份分档任务；撤回的单不办。"""
    waiting = _waiting_runs(conn, fit["id"])
    for run in waiting:
        job = enqueue(
            conn, GRADE_JOB,
            {"run_id": run["id"], "reference_code": fit["reference_code"],
             "production_code": run["production_code"], "model_id": fit["model_id"]},
        )
        conn.execute(
            "UPDATE tone_runs SET grade_job_id=%s, model_id=%s WHERE id=%s AND status='waiting'",
            (job["id"], fit["model_id"], run["id"]),
        )
    return len(waiting)


def execute_grade(conn, payload):
    run_id = payload["run_id"]
    run = conn.execute("SELECT * FROM tone_runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone()
    if run is None:
        raise DomainError(404, "Tone run not found")
    # 撤单抢在出档前办成：不再给该批发档。
    if run["status"] == CANCELLED:
        return {"run_id": run_id, "skipped": "cancelled"}
    if run["status"] == GRADED:
        return {"run_id": run_id, "skipped": "already_graded", "graded": 0}
    if run["status"] != WAITING:
        raise DomainError(409, f"Cannot grade a tone run in status {run['status']}")

    model_id = run["model_id"] or payload.get("model_id")
    model = conn.execute("SELECT * FROM tone_models WHERE id=%s", (model_id,)).fetchone()
    if model is None:
        raise DomainError(409, "The reference tone model is not ready yet")

    production = paired(conn, run["production_code"])
    if len(production) < 2:
        conn.execute(
            "UPDATE tone_runs SET status='failed', error=%s, completed_at=now() WHERE id=%s",
            ("Tone run has no usable recordings", run_id),
        )
        raise DomainError(409, "Tone run has no usable recordings")

    grades = classify_with_artifact(model["artifact"], production)
    for grade in grades:
        conn.execute(
            """INSERT INTO tone_grades
               (run_id, serial, band, pitch_hz, sustain_ms, drop_db, distance)
               VALUES (%(run_id)s,%(serial)s,%(band)s,%(pitch_hz)s,%(sustain_ms)s,%(drop_db)s,%(distance)s)""",
            {"run_id": run_id, **grade},
        )
    conn.execute(
        "UPDATE tone_runs SET status='graded', model_id=%s, completed_at=now() WHERE id=%s",
        (model["id"], run_id),
    )
    return {"run_id": run_id, "model_id": model["id"], "graded": len(grades)}


# 兼容旧入口名。
def execute(conn, payload):
    if "run_id" in payload:
        return execute_grade(conn, payload)
    return execute_fit(conn, payload)
