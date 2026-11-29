import logging
import signal
import threading
import time

from psycopg.types.json import Jsonb

from core.db import transaction
from core.errors import DomainError
from core.readiness import heartbeat
from domain.tasks import run
from domain import tone_runs

log = logging.getLogger(__name__)
stop = threading.Event()


def publish_heartbeat():
    while not stop.is_set():
        try:
            heartbeat()
        except Exception:
            log.exception("Cannot update heartbeat")
        stop.wait(3)


def recover_pending():
    """中断恢复：
    1. 执行到一半（running）的任务重新排队；
    2. 模型已存好但仍在等档、且没有分档任务的单，用该模型补办。
    """
    with transaction() as conn:
        conn.execute("UPDATE jobs SET status='queued' WHERE status='running'")
        orphans = conn.execute(
            """SELECT tr.id, tr.fit_id, tr.reference_code, tr.production_code, tf.model_id
               FROM tone_runs tr
               JOIN tone_fits tf ON tf.id=tr.fit_id
               WHERE tr.status='waiting' AND tf.model_id IS NOT NULL
                 AND (tr.grade_job_id IS NULL
                      OR (SELECT status FROM jobs WHERE id=tr.grade_job_id)='failed')
               ORDER BY tr.id FOR UPDATE OF tr""",
        ).fetchall()
        for entry in orphans:
            job = conn.execute(
                "INSERT INTO jobs (kind,payload) VALUES (%s,%s) RETURNING id",
                (tone_runs.GRADE_JOB, Jsonb({
                    "run_id": entry["id"],
                    "reference_code": entry["reference_code"],
                    "production_code": entry["production_code"],
                    "model_id": entry["model_id"],
                })),
            ).fetchone()
            conn.execute(
                "UPDATE tone_runs SET grade_job_id=%s, model_id=%s WHERE id=%s",
                (job["id"], entry["model_id"], entry["id"]),
            )
        if orphans:
            log.info("Re-enqueued %d interrupted grading runs", len(orphans))


def perform_one() -> bool:
    with transaction() as conn:
        job = conn.execute(
            "SELECT id, kind, payload FROM jobs WHERE status='queued' "
            "ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED"
        ).fetchone()
        if job is None:
            return False
        conn.execute("UPDATE jobs SET status='running' WHERE id=%s", (job["id"],))

        try:
            with conn.transaction():
                result = Jsonb(run(conn, job["kind"], job["payload"]))
                conn.execute(
                    "UPDATE jobs SET status='succeeded', result=%s, completed_at=now() WHERE id=%s",
                    (result, job["id"]),
                )
        except DomainError as exc:
            conn.execute(
                "UPDATE jobs SET status='failed', error=%s, completed_at=now() WHERE id=%s",
                (exc.detail, job["id"]),
            )
        except Exception:
            log.exception("Job %s failed", job["id"])
            conn.execute(
                "UPDATE jobs SET status='failed', error='Internal calculation error', completed_at=now() WHERE id=%s",
                (job["id"],),
            )
        return True


def main():
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    logging.basicConfig(level=logging.INFO)
    with transaction() as conn:
        conn.execute("SELECT 1 FROM jobs LIMIT 1")
    threading.Thread(target=publish_heartbeat, daemon=True).start()
    recover_pending()
    while not stop.is_set():
        try:
            if not perform_one():
                stop.wait(0.25)
        except Exception:
            log.exception("Worker could not transact")
            time.sleep(1)


if __name__ == "__main__":
    main()
