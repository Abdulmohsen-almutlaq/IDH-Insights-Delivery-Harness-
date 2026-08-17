-- Runs once, on first container start, BEFORE any data is loaded.
--
-- That ordering is the trap: `GRANT SELECT ON ALL TABLES IN SCHEMA public`
-- here would grant on zero tables, because the Olist tables do not exist yet.
-- ALTER DEFAULT PRIVILEGES is the fix — it covers tables created later by the
-- admin role. The seed script also issues an explicit grant at the end as a
-- belt-and-braces check.

CREATE ROLE aid_reader LOGIN PASSWORD 'aid_reader_dev_only';

GRANT CONNECT ON DATABASE aid TO aid_reader;
GRANT USAGE ON SCHEMA public TO aid_reader;

-- Future tables created by the admin role in public become readable.
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT SELECT ON TABLES TO aid_reader;

-- The ONLY place aid_reader may create anything. AUTHORIZATION makes it the
-- owner of this schema, so CREATE VIEW works here and nowhere else.
CREATE SCHEMA aid_scratch AUTHORIZATION aid_reader;

-- Resource guards, enforced by the server rather than by the prompt or the
-- SQL-validation gate. Both of those are defence in depth on top of this.
ALTER ROLE aid_reader SET statement_timeout = '30s';
ALTER ROLE aid_reader SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE aid_reader SET lock_timeout = '5s';

-- Deliberately NOT set: default_transaction_read_only = on.
-- It would block CREATE VIEW in aid_scratch and break the materialize node.
-- Write protection comes from the absence of INSERT/UPDATE/DELETE/DDL grants
-- outside aid_scratch, which is stricter and does not have that side effect.

COMMENT ON SCHEMA aid_scratch IS
    'Run-scoped views created by AI Data Investigation Platform. Owned by aid_reader; the only schema it can write to.';
