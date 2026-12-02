-- Add the paper-only customer's persisted equity observations and display preferences.
-- These tables live only in the isolated customer_paper schema. They do not alter
-- public customer, wallet, funding, withdrawal, or live-trading tables.

CREATE TABLE IF NOT EXISTS customer_paper.equity_snapshots (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer_id bigint NOT NULL CHECK (customer_id > 0),
    bucket_at timestamptz NOT NULL,
    observed_at timestamptz NOT NULL DEFAULT now(),
    equity numeric(38,18) NOT NULL CHECK (equity >= 0),
    cash_equity numeric(38,18),
    currency varchar(12) NOT NULL CHECK (currency = 'USDT'),
    valuation_source varchar(40) NOT NULL CHECK (valuation_source = 'PAPER_LEDGER_CASH_ONLY'),
    UNIQUE (customer_id, bucket_at)
);
CREATE INDEX IF NOT EXISTS ix_customer_paper_equity_customer_observed
    ON customer_paper.equity_snapshots (customer_id, observed_at);

CREATE TABLE IF NOT EXISTS customer_paper.workspace_preferences (
    customer_id bigint PRIMARY KEY CHECK (customer_id > 0),
    reduce_motion boolean NOT NULL DEFAULT false,
    compact_markets boolean NOT NULL DEFAULT false,
    touch_feedback boolean NOT NULL DEFAULT true,
    mobile_default_timeframe_days integer NOT NULL DEFAULT 30
        CHECK (mobile_default_timeframe_days IN (7, 30)),
    mobile_chart_crosshair_enabled boolean NOT NULL DEFAULT true,
    updated_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE customer_paper.equity_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.equity_snapshots FORCE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.workspace_preferences ENABLE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.workspace_preferences FORCE ROW LEVEL SECURITY;

REVOKE ALL PRIVILEGES ON TABLE customer_paper.equity_snapshots FROM PUBLIC;
REVOKE ALL PRIVILEGES ON TABLE customer_paper.workspace_preferences FROM PUBLIC;
DO $atlas_paper_optional_acl$
DECLARE
    role_name text;
BEGIN
    FOREACH role_name IN ARRAY ARRAY[
        'anon', 'authenticated', 'service_role', 'atlas_paper_reader'
    ] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            EXECUTE format(
                'REVOKE ALL PRIVILEGES ON TABLE customer_paper.equity_snapshots FROM %I',
                role_name
            );
            EXECUTE format(
                'REVOKE ALL PRIVILEGES ON TABLE customer_paper.workspace_preferences FROM %I',
                role_name
            );
        END IF;
    END LOOP;
END
$atlas_paper_optional_acl$;

GRANT SELECT, INSERT ON TABLE customer_paper.equity_snapshots TO atlas_customer_paper;
GRANT SELECT, INSERT, UPDATE ON TABLE customer_paper.workspace_preferences TO atlas_customer_paper;

REVOKE ALL PRIVILEGES ON SEQUENCE customer_paper.equity_snapshots_id_seq FROM PUBLIC;
DO $atlas_paper_optional_sequence_acl$
DECLARE
    role_name text;
BEGIN
    FOREACH role_name IN ARRAY ARRAY[
        'anon', 'authenticated', 'service_role', 'atlas_paper_reader'
    ] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            EXECUTE format(
                'REVOKE ALL PRIVILEGES ON SEQUENCE customer_paper.equity_snapshots_id_seq FROM %I',
                role_name
            );
        END IF;
    END LOOP;
END
$atlas_paper_optional_sequence_acl$;
GRANT USAGE, SELECT ON SEQUENCE customer_paper.equity_snapshots_id_seq TO atlas_customer_paper;

-- Initial policy form; the following migration pins current_setting in an initplan.
DROP POLICY IF EXISTS customer_paper_tenant ON customer_paper.equity_snapshots;
CREATE POLICY customer_paper_tenant ON customer_paper.equity_snapshots
    FOR ALL TO atlas_customer_paper
    USING (customer_id = (SELECT NULLIF(current_setting('app.customer_id', true), '')::bigint))
    WITH CHECK (customer_id = (SELECT NULLIF(current_setting('app.customer_id', true), '')::bigint));

DROP POLICY IF EXISTS customer_paper_tenant ON customer_paper.workspace_preferences;
CREATE POLICY customer_paper_tenant ON customer_paper.workspace_preferences
    FOR ALL TO atlas_customer_paper
    USING (customer_id = (SELECT NULLIF(current_setting('app.customer_id', true), '')::bigint))
    WITH CHECK (customer_id = (SELECT NULLIF(current_setting('app.customer_id', true), '')::bigint));

DROP TRIGGER IF EXISTS trg_customer_paper_equity_snapshots_immutable
    ON customer_paper.equity_snapshots;
CREATE TRIGGER trg_customer_paper_equity_snapshots_immutable
    BEFORE UPDATE OR DELETE ON customer_paper.equity_snapshots
    FOR EACH ROW EXECUTE FUNCTION customer_paper.reject_mutation();
