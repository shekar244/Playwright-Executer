-- Current Grid coordinator PostgreSQL schema. Safe on an empty database.
BEGIN;

CREATE TABLE IF NOT EXISTS runners (
    runner_id VARCHAR NOT NULL,
    browser VARCHAR,
    status VARCHAR NOT NULL,
    current_chunk VARCHAR,
    run_id VARCHAR,
    environment VARCHAR,
    started_at TIMESTAMP WITH TIME ZONE,
    last_seen TIMESTAMP WITH TIME ZONE,
    view_host VARCHAR,
    view_secret VARCHAR,
    live_log TEXT,
    PRIMARY KEY (runner_id)
);

CREATE TABLE IF NOT EXISTS test_runs (
    run_id VARCHAR NOT NULL,
    environment VARCHAR NOT NULL,
    browsers JSON NOT NULL,
    tests JSON NOT NULL,
    chunk_size INTEGER NOT NULL,
    requested_by VARCHAR,
    repo VARCHAR,
    sha VARCHAR,
    test_data_ref VARCHAR,
    pytest_args JSON,
    created_at TIMESTAMP WITH TIME ZONE,
    PRIMARY KEY (run_id)
);

CREATE INDEX IF NOT EXISTS ix_test_runs_created_at
    ON test_runs(created_at);

CREATE TABLE IF NOT EXISTS test_queue (
    chunk_id VARCHAR NOT NULL,
    run_id VARCHAR,
    status VARCHAR,
    browser VARCHAR NOT NULL,
    environment VARCHAR NOT NULL,
    tests JSON NOT NULL,
    assigned_runner VARCHAR,
    results JSON,
    tests_passed INTEGER NOT NULL,
    tests_failed INTEGER NOT NULL,
    tests_skipped INTEGER NOT NULL,
    repo VARCHAR,
    sha VARCHAR,
    test_data_ref VARCHAR,
    lease_token VARCHAR,
    pytest_args JSON,
    created_at TIMESTAMP WITH TIME ZONE,
    updated_at TIMESTAMP WITH TIME ZONE,
    PRIMARY KEY (chunk_id)
);

CREATE INDEX IF NOT EXISTS ix_test_queue_browser
    ON test_queue(browser);
CREATE INDEX IF NOT EXISTS ix_test_queue_run_id
    ON test_queue(run_id);
CREATE INDEX IF NOT EXISTS ix_test_queue_status
    ON test_queue(status);
CREATE INDEX IF NOT EXISTS ix_test_queue_chunk_id
    ON test_queue(chunk_id);

COMMIT;
