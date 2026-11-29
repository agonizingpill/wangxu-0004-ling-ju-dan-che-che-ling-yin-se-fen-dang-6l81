-- 分档单（tone_runs）从“一对一拟合任务”改为按参考批共享同一份拟合模型。
-- 同一参考批的所有分档单只产生一份拟合单（tone_fits），拟合完成后模型持久化，
-- 供当前及后来的分档单复用；分档单可在出档前撤回。

DROP TABLE IF EXISTS kit_bells;
DROP TABLE IF EXISTS teaching_kits;
DROP TABLE IF EXISTS tone_grades;
DROP TABLE IF EXISTS tone_runs;

-- 参考批级别的拟合单：每个参考批至多一条。
CREATE TABLE tone_fits (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    reference_code text NOT NULL UNIQUE REFERENCES bell_batches(code),
    fit_job_id bigint NOT NULL REFERENCES jobs(id),
    model_id bigint,
    requested_at timestamptz NOT NULL DEFAULT now()
);

-- 拟合产物：标准化参数、簇中心与定档映射按参考批持久化，供后续分档单复用。
CREATE TABLE tone_models (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    reference_code text NOT NULL UNIQUE REFERENCES bell_batches(code),
    fit_id bigint NOT NULL UNIQUE REFERENCES tone_fits(id),
    artifact jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- 分档单：一个生产批对一个参考批至多保留一张在办（未撤回）单。
CREATE TABLE tone_runs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    reference_code text NOT NULL REFERENCES bell_batches(code),
    production_code text NOT NULL REFERENCES bell_batches(code),
    fit_id bigint NOT NULL REFERENCES tone_fits(id),
    grade_job_id bigint REFERENCES jobs(id),
    model_id bigint REFERENCES tone_models(id),
    requested_by bigint NOT NULL REFERENCES users(id),
    status text NOT NULL DEFAULT 'waiting'
        CHECK (status IN ('waiting', 'cancelled', 'graded', 'failed')),
    error text,
    requested_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    CHECK (reference_code <> production_code),
    CHECK ((status = 'waiting') = (completed_at IS NULL)),
    UNIQUE (reference_code, production_code)
);
CREATE INDEX tone_runs_waiting ON tone_runs(fit_id) WHERE status = 'waiting';

CREATE TABLE tone_grades (
    run_id bigint NOT NULL REFERENCES tone_runs(id),
    serial text NOT NULL REFERENCES bells(serial),
    band smallint NOT NULL CHECK (band BETWEEN 1 AND 3),
    pitch_hz real NOT NULL,
    sustain_ms real NOT NULL,
    drop_db real NOT NULL,
    distance real NOT NULL CHECK (distance >= 0),
    PRIMARY KEY (run_id, serial)
);

-- 教学盒表随 tone_runs 重建（结构与 030 迁移一致，外键指向新分档单）。
CREATE TABLE teaching_kits (
    code text PRIMARY KEY,
    run_id bigint NOT NULL REFERENCES tone_runs(id),
    receiving_shop text NOT NULL,
    packed_by bigint NOT NULL REFERENCES users(id),
    sealed_at timestamptz,
    sealed_by bigint REFERENCES users(id),
    CHECK ((sealed_at IS NULL) = (sealed_by IS NULL)),
    UNIQUE (code, run_id)
);
CREATE TABLE kit_bells (
    kit_code text NOT NULL,
    run_id bigint NOT NULL,
    serial text PRIMARY KEY,
    side text NOT NULL CHECK (side IN ('lead', 'echo')),
    UNIQUE (kit_code, side),
    FOREIGN KEY (kit_code, run_id) REFERENCES teaching_kits(code, run_id),
    FOREIGN KEY (run_id, serial) REFERENCES tone_grades(run_id, serial)
);
