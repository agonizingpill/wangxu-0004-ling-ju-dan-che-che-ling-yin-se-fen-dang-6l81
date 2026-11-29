from core.errors import DomainError
from domain import tone_runs


def run(conn, kind, payload):
    if kind == tone_runs.FIT_JOB:
        return tone_runs.execute_fit(conn, payload)
    if kind == tone_runs.GRADE_JOB:
        return tone_runs.execute_grade(conn, payload)
    raise DomainError(404, f"Unknown bell workshop job {kind}")
