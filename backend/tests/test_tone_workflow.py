"""端到端测试：同一参考批的多分档单共享一次拟合、撤单、模型持久化与中断恢复。

运行（需先按仓库根 README 提供 DATABASE_URL / REDIS_URL / PROJECT_ID / JWT_SECRET）：
    python -m pytest backend/tests/test_tone_workflow.py -v
"""

import pytest
from fastapi.testclient import TestClient

from core.db import transaction
from core.queue_worker import perform_one, recover_pending
from main import app

REF_PREFIX = "REF-E2E"
PROD_PREFIX = "PROD-E2E"
PASS = "e2e-secret"


def _cleanup(conn):
    conn.execute("DELETE FROM kit_bells")
    conn.execute("DELETE FROM teaching_kits")
    conn.execute("DELETE FROM tone_grades")
    conn.execute("DELETE FROM tone_runs")
    conn.execute("DELETE FROM tone_models")
    conn.execute("DELETE FROM tone_fits")
    conn.execute("DELETE FROM jobs")
    conn.execute("DELETE FROM bell_readings WHERE serial LIKE 'E2E-%'")
    conn.execute("DELETE FROM bells WHERE serial LIKE 'E2E-%'")
    conn.execute("DELETE FROM bell_batches WHERE code LIKE 'REF-E2E-%' OR code LIKE 'PROD-E2E-%'")


def _make_user(conn, username, role):
    from core.passwords import encode_password
    conn.execute(
        "INSERT INTO users(username,password,role) VALUES (%s,%s,%s) "
        "ON CONFLICT (username) DO UPDATE SET password=EXCLUDED.password, role=EXCLUDED.role",
        (username, encode_password(PASS), role),
    )


@pytest.fixture(scope="session")
def client():
    from core.bootstrap import migrate
    migrate()
    with transaction() as conn:
        _cleanup(conn)
        _make_user(conn, "e2e_operator", "operator")
        _make_user(conn, "e2e_admin", "admin")
        _make_user(conn, "e2e_viewer", "viewer")
    with TestClient(app) as c:
        yield c
    with transaction() as conn:
        _cleanup(conn)


@pytest.fixture
def operator(client):
    with transaction() as conn:
        _cleanup(conn)
    resp = client.post("/auth/login", json={"username": "e2e_operator", "password": PASS})
    assert resp.status_code == 200
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest.fixture
def admin(client):
    resp = client.post("/auth/login", json={"username": "e2e_admin", "password": PASS})
    assert resp.status_code == 200
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _sealed_batch(client, headers, code, lane, groups=(1200, 2470, 4350), per_group=3):
    client.post(
        "/bell-batches",
        headers=headers,
        json={"code": code, "sponsor": "E2E 工坊", "recorded_on": "2026-11-28", "lane": lane},
    )
    index = 0
    for group, pitch in enumerate(groups, 1):
        for offset in range(per_group):
            serial = f"E2E-{code}-{index}"
            index += 1
            r = client.post(
                f"/bell-batches/{code}/bells",
                headers=headers,
                json={"serial": serial, "striker": "spring", "material": "brass"},
            )
            assert r.status_code == 201, r.text
            sustain = 180 + group * 90 + offset * 5
            drop = 12 + group
            for position, level in (("bench", 88), ("corridor", 88 - drop)):
                r = client.put(
                    f"/bells/{serial}/readings/{position}",
                    headers=headers,
                    json={"pitch_hz": pitch + offset * 17, "sustain_ms": sustain, "level_db": level},
                )
                assert r.status_code == 200, r.text
    r = client.post(f"/bell-batches/{code}/seal", headers=headers)
    assert r.status_code == 200, r.text


def _pump_jobs(limit=20):
    """驱动一次内存中的 worker 循环，返回处理的任务数。"""
    processed = 0
    for _ in range(limit):
        if not perform_one():
            break
        processed += 1
    return processed


def _submit_run(client, headers, ref, prod):
    r = client.post("/tone-runs", headers=headers, json={"reference": ref, "production": prod})
    assert r.status_code == 202, r.text
    return r.json()["run"]["id"]


def test_shared_fit_cancellation_and_reuse(client, operator):
    ref = f"{REF_PREFIX}-SHARED"
    p1, p2, p3 = f"{PROD_PREFIX}-A", f"{PROD_PREFIX}-B", f"{PROD_PREFIX}-C"
    _sealed_batch(client, operator, ref, "reference")
    for prod in (p1, p2, p3):
        _sealed_batch(client, operator, prod, "production")

    # 三张分档单同时提交，只允许产生一份拟合单。
    run1 = _submit_run(client, operator, ref, p1)
    run2 = _submit_run(client, operator, ref, p2)
    run3 = _submit_run(client, operator, ref, p3)
    with transaction() as conn:
        fits = conn.execute("SELECT * FROM tone_fits WHERE reference_code=%s", (ref,)).fetchall()
        fit_jobs = conn.execute(
            "SELECT j.* FROM jobs j JOIN tone_fits tf ON tf.fit_job_id=j.id WHERE tf.reference_code=%s",
            (ref,),
        ).fetchall()
    assert len(fits) == 1
    assert len(fit_jobs) == 1
    fit = fits[0]

    # 出档前撤回 run2。
    r = client.post(f"/tone-runs/{run2}/withdraw", headers=operator)
    assert r.status_code == 200
    assert r.json()["run"]["status"] == "cancelled"

    # 拟合还没开始：没有任何分档任务，worker 先跑拟合，再为未撤回的单补推断任务。
    assert _pump_jobs() == 3  # 1 拟合 + 2 分档
    detail1 = client.get(f"/tone-runs/{run1}", headers=operator).json()
    detail2 = client.get(f"/tone-runs/{run2}", headers=operator).json()
    detail3 = client.get(f"/tone-runs/{run3}", headers=operator).json()
    assert detail1["run"]["status"] == "graded"
    assert detail3["run"]["status"] == "graded"
    assert len(detail1["grades"]) == 9
    assert len(detail3["grades"]) == 9
    # 撤单抢在出档前办成：不发档、无档号、无模型编号。
    assert detail2["run"]["status"] == "cancelled"
    assert detail2["grades"] == []
    assert detail2["model"] is None
    assert detail2["run"]["model_id"] is None

    # 两个出档单使用同一个模型编号（拟合后重新查询，避免拿到拟合前的快照）。
    with transaction() as conn:
        fit_model_id = conn.execute(
            "SELECT model_id FROM tone_fits WHERE id=%s", (fit["id"],)
        ).fetchone()["model_id"]
    assert detail1["run"]["model_id"] == detail3["run"]["model_id"] == fit_model_id
    assert detail1["model"]["reference_code"] == ref

    # 模型接口可按编号查询。
    model_id = detail1["run"]["model_id"]
    listing = client.get("/tone-models", headers=operator).json()["models"]
    assert any(m["id"] == model_id and m["reference_code"] == ref for m in listing)
    artifact = client.get(f"/tone-models/{model_id}", headers=operator).json()
    assert artifact["artifact"]["centers_standard"] and artifact["artifact"]["seed"] == 117

    # 模型存好后再来的单：不再拟合，直接复用该模型出档。
    p4 = f"{PROD_PREFIX}-D"
    _sealed_batch(client, operator, p4, "production")
    run4 = _submit_run(client, operator, ref, p4)
    with transaction() as conn:
        assert conn.execute(
            "SELECT count(*) AS n FROM tone_fits WHERE reference_code=%s", (ref,)
        ).fetchone()["n"] == 1
    assert _pump_jobs() == 1  # 只有一个分档任务，没有新拟合
    detail4 = client.get(f"/tone-runs/{run4}", headers=operator).json()
    assert detail4["run"]["status"] == "graded"
    assert detail4["run"]["model_id"] == model_id

    # 已撤单的批次重新提交应被拒绝；重复提交在办单返回同一张单。
    dup = client.post("/tone-runs", headers=operator, json={"reference": ref, "production": p2})
    assert dup.status_code == 409
    again = client.post("/tone-runs", headers=operator, json={"reference": ref, "production": p1})
    assert again.status_code == 202
    assert again.json()["run"]["id"] == run1


def test_recovery_after_interruption(client, operator):
    ref = f"{REF_PREFIX}-RECOVER"
    p1, p2 = f"{PROD_PREFIX}-REC-A", f"{PROD_PREFIX}-REC-B"
    _sealed_batch(client, operator, ref, "reference")
    for prod in (p1, p2):
        _sealed_batch(client, operator, prod, "production")

    run1 = _submit_run(client, operator, ref, p1)
    run2 = _submit_run(client, operator, ref, p2)
    # 拟合完成：模型已存好，分档任务已排队但尚未执行。
    assert _pump_jobs(limit=1) == 1
    with transaction() as conn:
        model_id = conn.execute(
            "SELECT model_id FROM tone_fits WHERE reference_code=%s", (ref,)
        ).fetchone()["model_id"]
        queued_grade_jobs = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE kind='assign-bell-tone-bands' AND status='queued'"
        ).fetchone()["n"]
        assert model_id is not None
        assert queued_grade_jobs == 2

    # 模拟中断：排队任务与执行中任务在恢复时重新排队；等档单不丢。
    with transaction() as conn:
        conn.execute("UPDATE jobs SET status='running' WHERE kind='assign-bell-tone-bands'")
    recover_pending()
    with transaction() as conn:
        assert conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE kind='assign-bell-tone-bands' AND status='queued'"
        ).fetchone()["n"] == 2

    # 模型存好后中断，恢复时用这份模型补办还在等档的单。
    assert _pump_jobs() == 2
    for run_id in (run1, run2):
        detail = client.get(f"/tone-runs/{run_id}", headers=operator).json()
        assert detail["run"]["status"] == "graded"
        assert detail["run"]["model_id"] == model_id
        assert len(detail["grades"]) == 9


def test_orphan_waiting_run_is_re_enqueued_on_recovery(client, operator):
    # 模型已存好但分档任务缺失（历史/异常遗留）的等档单，恢复时补办。
    ref = f"{REF_PREFIX}-ORPHAN"
    prod = f"{PROD_PREFIX}-ORPHAN"
    _sealed_batch(client, operator, ref, "reference")
    _sealed_batch(client, operator, prod, "production")
    run_id = _submit_run(client, operator, ref, prod)
    assert _pump_jobs(limit=1) == 1  # 拟合完成，分档任务已排队但未执行
    with transaction() as conn:
        model_id = conn.execute(
            "SELECT model_id FROM tone_fits WHERE reference_code=%s", (ref,)
        ).fetchone()["model_id"]
        # 模拟分档任务在出档前失败，分档单仍处于等档状态。
        conn.execute(
            "UPDATE jobs SET status='failed', error='simulated interruption', completed_at=now() "
            "WHERE id=(SELECT grade_job_id FROM tone_runs WHERE id=%s)",
            (run_id,),
        )
    recover_pending()
    assert _pump_jobs() == 1
    detail = client.get(f"/tone-runs/{run_id}", headers=operator).json()
    assert detail["run"]["status"] == "graded"
    assert detail["run"]["model_id"] == model_id


def test_persisted_model_matches_inline_classification(client, operator):
    # 持久化模型推断结果必须与即时拟合推断一致（确定性种子 117）。
    ref = f"{REF_PREFIX}-PARITY"
    prod = f"{PROD_PREFIX}-PARITY"
    _sealed_batch(client, operator, ref, "reference")
    _sealed_batch(client, operator, prod, "production")
    run_id = _submit_run(client, operator, ref, prod)
    assert _pump_jobs(limit=2) == 2
    detail = client.get(f"/tone-runs/{run_id}", headers=operator).json()
    persisted = {(g["serial"], g["band"]) for g in detail["grades"]}

    from domain.kmeans_model import classify
    from domain.measurements import paired
    with transaction() as conn:
        grades, _ = classify(paired(conn, ref), paired(conn, prod))
    inline = {(g["serial"], g["band"]) for g in grades}
    assert persisted == inline


def test_kit_flow_uses_graded_run(client, operator, admin):
    ref = f"{REF_PREFIX}-KIT"
    prod = f"{PROD_PREFIX}-KIT"
    _sealed_batch(client, operator, ref, "reference")
    _sealed_batch(client, operator, prod, "production", per_group=2)
    run_id = _submit_run(client, operator, ref, prod)
    assert _pump_jobs(limit=3) == 2  # 拟合 + 分档
    detail = client.get(f"/tone-runs/{run_id}", headers=operator).json()
    assert detail["run"]["status"] == "graded"

    # 同档两枚铃配盒；同一铃不能重复占盒。
    first_band = detail["grades"][0]["band"]
    same_band = [g["serial"] for g in detail["grades"] if g["band"] == first_band]
    lead, echo = same_band[0], same_band[1]
    r = client.post(
        "/teaching-kits",
        headers=operator,
        json={"code": "E2E-KIT-1", "run_id": run_id, "receiving_shop": "三号教室",
              "lead": lead, "echo": echo},
    )
    assert r.status_code == 201, r.text

    reused = client.post(
        "/teaching-kits",
        headers=operator,
        json={"code": "E2E-KIT-2", "run_id": run_id, "receiving_shop": "四号教室",
              "lead": lead, "echo": same_band[2] if len(same_band) > 2 else echo},
    )
    assert reused.status_code == 409

    # 配盒人无权执行发车（仅班长可操作），第二人（班长）确认后发车。
    forbidden = client.post("/teaching-kits/E2E-KIT-1/dispatch", headers=operator)
    assert forbidden.status_code == 403
    dispatched = client.post("/teaching-kits/E2E-KIT-1/dispatch", headers=admin)
    assert dispatched.status_code == 200
    assert dispatched.json()["kit"]["sealed_at"] is not None
