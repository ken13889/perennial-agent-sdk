BEGIN TRANSACTION;
CREATE TABLE review_submissions (
            run_id TEXT NOT NULL,
            generation INTEGER NOT NULL,
            submission_key TEXT NOT NULL,
            expected_request_id TEXT NOT NULL,
            binding_sha256 TEXT NOT NULL,
            request_id TEXT,
            action_sha256 TEXT,
            state TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (run_id, generation)
        );
CREATE TABLE runs (
            run_id TEXT PRIMARY KEY,
            phase TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1,
            operation_owner TEXT,
            operation_kind TEXT,
            operation_started_at REAL,
            operation_expires_at REAL,
            reason TEXT,
            review_error TEXT,
            updated_at REAL NOT NULL
        );
INSERT INTO "runs" VALUES('run-000000000001','queued',4,'process-b','review',1794829732.6921327,1794830632.6921327,NULL,NULL,1794829732.6921327);
CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at REAL NOT NULL, checksum TEXT NOT NULL);
INSERT INTO "schema_migrations" VALUES(1,1794829732.67909,'969');
CREATE UNIQUE INDEX review_submissions_key ON review_submissions(submission_key);
COMMIT;
