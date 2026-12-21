-- The sink is the "outside world": every row in refunds is a side effect that
-- really happened. The checker counts these rows; nothing else is trusted.

-- One sink at a time runs this file. CREATE ... IF NOT EXISTS is not safe against another
-- session creating the same thing: two sinks starting on one empty database made one of
-- them fail with a unique violation in pg_class. The lock belongs to the transaction, so
-- PostgreSQL releases it at the commit, or when the connection of a sink that died ends.
-- The number only has to be the same in every sink (it is "ctsink" in ASCII). The wait is
-- limited to less than the local stack waits for a sink (30 s); the statements below keep
-- the server's own lock_timeout.
--
-- READ COMMITTED first, whatever the database's default is: at a stricter level the lock's
-- own SELECT fixes what this transaction sees, so after the wait the INSERT into sink_meta
-- below failed on the other sink's row, which it could not see.
SET TRANSACTION ISOLATION LEVEL READ COMMITTED;
SET LOCAL lock_timeout = '20s';
SELECT pg_advisory_xact_lock(109351803645547);
SET LOCAL lock_timeout TO DEFAULT;

CREATE TABLE IF NOT EXISTS refunds (
    id              BIGSERIAL PRIMARY KEY,
    order_id        TEXT        NOT NULL,
    amount_cents    INTEGER     NOT NULL CHECK (amount_cents > 0),
    idempotency_key TEXT,
    request_hash    TEXT        NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Which sink process committed the refund (a random ID per process). Several sinks can
-- share one database, so this is what tells a run's own refunds from anyone else's.
-- NULL: written before this column existed. Added later, hence the ALTER.
ALTER TABLE refunds ADD COLUMN IF NOT EXISTS sink_instance TEXT;
CREATE INDEX IF NOT EXISTS refunds_sink_instance_idx ON refunds (sink_instance);

-- Deduplication is enforced by the database, not by application code that
-- checks first and inserts second: two concurrent requests with the same key
-- cannot both insert. Rows without a key are never deduplicated.
CREATE UNIQUE INDEX IF NOT EXISTS refunds_idempotency_key_uq
    ON refunds (idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS refunds_order_id_idx ON refunds (order_id);

-- Every request the sink received, including replays and conflicts. This is
-- what separates "the client sent it twice" from "the effect happened twice".
CREATE TABLE IF NOT EXISTS request_log (
    id              BIGSERIAL PRIMARY KEY,
    order_id        TEXT        NOT NULL,
    idempotency_key TEXT,
    outcome         TEXT        NOT NULL CHECK (outcome IN ('created', 'replayed', 'conflict')),
    received_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS request_log_order_id_idx ON request_log (order_id);

-- Whether a fault was applied to this request. Added after the first release,
-- so it is an ALTER: databases created earlier gain the column on startup.
ALTER TABLE request_log ADD COLUMN IF NOT EXISTS fault_applied BOOLEAN NOT NULL DEFAULT false;

-- The refund this request created or was answered with, so a duplicate can be
-- traced to the request that made it. Also added later, hence the ALTER.
ALTER TABLE request_log ADD COLUMN IF NOT EXISTS refund_id BIGINT;

-- Which sink process answered the request, as in refunds.sink_instance. A call for an
-- order the agent was not given can be a replay, which leaves no new refund row.
ALTER TABLE request_log ADD COLUMN IF NOT EXISTS sink_instance TEXT;
CREATE INDEX IF NOT EXISTS request_log_sink_instance_idx ON request_log (sink_instance);

-- Changes on every /control/reset, which empties the tables; a restart keeps it. So a
-- reader that sees another value knows that rows it read before may be gone.
CREATE TABLE IF NOT EXISTS sink_meta (
    one             BOOLEAN PRIMARY KEY DEFAULT true CHECK (one),
    data_generation TEXT    NOT NULL
);
INSERT INTO sink_meta (data_generation) VALUES (md5(random()::text || clock_timestamp()::text))
    ON CONFLICT DO NOTHING;

-- Armed faults. "remaining" counts how many more effect-creating requests for
-- this order will have their response delayed after the effect is committed.
-- Replays and conflicts create no effect and do not consume a fault.
CREATE TABLE IF NOT EXISTS faults (
    order_id   TEXT PRIMARY KEY,
    mode       TEXT             NOT NULL CHECK (mode IN ('commit_then_delay')),
    delay_s    DOUBLE PRECISION NOT NULL CHECK (delay_s >= 0),
    remaining  INTEGER          NOT NULL CHECK (remaining >= 0)
);
