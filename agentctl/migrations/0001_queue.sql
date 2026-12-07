-- 0001_queue.sql — the queue schema.
-- Plain SQL, no psql meta-commands. The queue is the board: every table the
-- engine needs is defined here so later cards add behaviour, not columns.

CREATE TABLE schema_migrations (
    version int PRIMARY KEY,
    name text NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE projects (
    id bigserial PRIMARY KEY,
    slug text NOT NULL UNIQUE,
    owner text NOT NULL,
    repo text NOT NULL,
    default_branch text NOT NULL DEFAULT 'main',
    concurrency_limit int NOT NULL DEFAULT 1 CHECK (concurrency_limit >= 1),
    worker_image text,
    protected_paths text[] NOT NULL DEFAULT '{}',
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (owner, repo)
);

CREATE TABLE tasks (
    id bigserial PRIMARY KEY,
    project_id bigint NOT NULL REFERENCES projects,
    title text NOT NULL,
    body text NOT NULL DEFAULT '',
    acceptance text NOT NULL,
    priority int NOT NULL DEFAULT 0,
    state text NOT NULL DEFAULT 'parked' CHECK (state IN
        ('parked','queued','claimed','building','reviewing','done','failed','cancelled')),
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    released_at timestamptz,
    claimed_by text,
    claim_epoch bigint NOT NULL DEFAULT 0,
    claimed_at timestamptz,
    lease_expires_at timestamptz,
    reclaims int NOT NULL DEFAULT 0,
    branch text,
    base_sha text,
    head_sha text,
    pr_number int,
    pr_url text,
    failure_reason text
);

CREATE TABLE task_stages (
    id bigserial PRIMARY KEY,
    task_id bigint NOT NULL REFERENCES tasks ON DELETE CASCADE,
    ordinal int NOT NULL,
    type text NOT NULL CHECK (type IN ('test','implementation','report')),
    UNIQUE (task_id, ordinal)
);

CREATE TABLE task_workers (
    id bigserial PRIMARY KEY,
    stage_id bigint NOT NULL REFERENCES task_stages ON DELETE CASCADE,
    ordinal int NOT NULL,
    profile text NOT NULL,
    paths text[] NOT NULL DEFAULT '{}',
    UNIQUE (stage_id, ordinal)
);

CREATE TABLE task_dependencies (
    blocker_id bigint NOT NULL REFERENCES tasks ON DELETE CASCADE,
    blocked_id bigint NOT NULL REFERENCES tasks ON DELETE CASCADE,
    PRIMARY KEY (blocker_id, blocked_id),
    CHECK (blocker_id <> blocked_id)
);

CREATE TABLE attempts (
    id bigserial PRIMARY KEY,
    task_id bigint NOT NULL REFERENCES tasks ON DELETE CASCADE,
    epoch bigint NOT NULL,
    stage_id bigint REFERENCES task_stages,
    worker_id bigint REFERENCES task_workers,
    attempt_no int NOT NULL,
    outcome text NOT NULL DEFAULT 'running' CHECK (outcome IN
        ('running','pass','fail','infra_error')),
    reason text,
    base_sha text,
    head_sha text,
    exit_code int,
    tests_total int,
    tests_failed int,
    tests_errors int,
    tests_skipped int,
    tokens_in int,
    tokens_out int,
    turns int,
    model_id text,
    failure_report text,
    evidence jsonb NOT NULL DEFAULT '{}',
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    duration_ms int,
    UNIQUE (task_id, epoch, worker_id, attempt_no)
);

CREATE TABLE frozen_files (
    task_id bigint NOT NULL REFERENCES tasks ON DELETE CASCADE,
    epoch bigint NOT NULL,
    path text NOT NULL,
    sha256 text NOT NULL,
    attempt_id bigint NOT NULL REFERENCES attempts,
    PRIMARY KEY (task_id, epoch, path)
);

-- The event log: an event must never fail on a reference, so no foreign keys.
CREATE TABLE events (
    id bigserial PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now(),
    component text NOT NULL,
    kind text NOT NULL,
    project_id bigint,
    task_id bigint,
    epoch bigint,
    attempt_id bigint,
    payload jsonb NOT NULL DEFAULT '{}'
);

CREATE TABLE projection_state (
    task_id bigint PRIMARY KEY REFERENCES tasks ON DELETE CASCADE,
    issue_number int,
    last_written_hash text,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE builder_control (
    project_id bigint PRIMARY KEY REFERENCES projects ON DELETE CASCADE,
    desired text NOT NULL DEFAULT 'running' CHECK (desired IN ('running','paused','stopped')),
    updated_by text,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE builder_status (
    project_id bigint PRIMARY KEY REFERENCES projects ON DELETE CASCADE,
    builder_id text,
    state text,
    heartbeat_at timestamptz,
    in_flight jsonb NOT NULL DEFAULT '[]',
    queue_depth int NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX idx_tasks_project_state_priority ON tasks (project_id, state, priority, id);
CREATE INDEX idx_tasks_state_lease ON tasks (state, lease_expires_at);
CREATE INDEX idx_attempts_task_epoch ON attempts (task_id, epoch);
CREATE INDEX idx_events_project_id_desc ON events (project_id, id DESC);
CREATE INDEX idx_events_task_id ON events (task_id, id);

-- The only definition of workability: a queued Task whose every blocker is done.
CREATE VIEW workable_tasks AS
SELECT t.*
FROM tasks t
WHERE t.state = 'queued'
  AND NOT EXISTS (
      SELECT 1
      FROM task_dependencies d
      JOIN tasks b ON b.id = d.blocker_id
      WHERE d.blocked_id = t.id
        AND b.state <> 'done'
  );