-- 拟合/分档任务在执行期间标记为 running，便于中断后识别并恢复。
ALTER TABLE jobs DROP CONSTRAINT jobs_status_check;
ALTER TABLE jobs ADD CONSTRAINT jobs_status_check
    CHECK (status IN ('queued', 'running', 'succeeded', 'failed'));
CREATE INDEX jobs_status_kind ON jobs(kind, status);
