-- A paper-only identity namespace for staging users. This never creates or
-- associates public.customer_profiles rows and never changes real-money schemas.

DO $atlas_paper_identity_range$
DECLARE
    existing_max bigint;
BEGIN
    -- The operator schema provisioner may create this table before Supabase
    -- migrations are applied. In that case its allocated IDs are expected and
    -- the creation-time collision guard must not reject the already provisioned
    -- mapping table on a subsequent migration run.
    IF to_regclass('customer_paper.identities') IS NULL THEN
        -- Every customer-owned table must participate in collision detection.
        -- Orders are intentionally checked independently of accounts: legacy or
        -- partially repaired tenants may still have order rows without an account row.
        SELECT GREATEST(
            COALESCE((SELECT MAX(customer_id) FROM customer_paper.accounts), 0),
            COALESCE((SELECT MAX(customer_id) FROM customer_paper.journals), 0),
            COALESCE((SELECT MAX(customer_id) FROM customer_paper.journal_lines), 0),
            COALESCE((SELECT MAX(customer_id) FROM customer_paper.orders), 0),
            COALESCE((SELECT MAX(customer_id) FROM customer_paper.fills), 0),
            COALESCE((SELECT MAX(customer_id) FROM customer_paper.order_events), 0),
            COALESCE((SELECT MAX(customer_id) FROM customer_paper.position_events), 0),
            COALESCE((SELECT MAX(customer_id) FROM customer_paper.equity_snapshots), 0),
            COALESCE((SELECT MAX(customer_id) FROM customer_paper.workspace_preferences), 0)
        )
          INTO existing_max;
        IF existing_max >= 8100000000000000000 THEN
            RAISE EXCEPTION
                'paper identity ID range is not above existing customer IDs; refusing to create identity mapping table';
        END IF;
    END IF;
END
$atlas_paper_identity_range$;

CREATE TABLE IF NOT EXISTS customer_paper.identities (
    customer_id bigint GENERATED ALWAYS AS IDENTITY
        (START WITH 8100000000000000000 INCREMENT BY 1) PRIMARY KEY,
    auth_user_id uuid NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Keep the next Auth-backed paper tenant ID above every existing tenant, even
-- when identities was created by an earlier operator run. This repairs a stale
-- sequence before any newly confirmed user can receive a numeric paper ID.
DO $atlas_paper_identity_sequence_sync$
DECLARE
    legacy_tenant_max bigint;
    identity_max bigint;
    sequence_high_water bigint;
    next_customer_id bigint;
    relation_row record;
    tenant_table_name text;
    caller_is_superuser boolean := false;
    forced_tables text[] := ARRAY[]::text[];
BEGIN
    -- Serialize identity allocation and freeze tenant-ID writes while the maximum
    -- is calculated. SHARE blocks DML but keeps ordinary readers available.
    LOCK TABLE customer_paper.identities IN ACCESS EXCLUSIVE MODE;
    LOCK TABLE customer_paper.accounts,
               customer_paper.equity_snapshots,
               customer_paper.fills,
               customer_paper.journal_lines,
               customer_paper.journals,
               customer_paper.order_events,
               customer_paper.orders,
               customer_paper.position_events,
               customer_paper.workspace_preferences
        IN SHARE MODE;

    SELECT rolsuper
      INTO caller_is_superuser
      FROM pg_roles
     WHERE rolname = current_user;

    -- FORCE ROW LEVEL SECURITY also filters a table's non-BYPASSRLS owner.
    -- Temporarily remove FORCE (not ENABLE) so the owner can see every tenant
    -- row for collision repair. Locks above keep these relations stable until
    -- the original FORCE state is restored in this same transaction.
    FOR relation_row IN
        SELECT expected.table_name,
               c.oid AS relation_oid,
               c.relforcerowsecurity,
               pg_get_userbyid(c.relowner) AS table_owner
          FROM unnest(ARRAY[
              'accounts', 'equity_snapshots', 'fills', 'identities',
              'journal_lines', 'journals', 'order_events', 'orders',
              'position_events', 'workspace_preferences'
          ]::text[]) AS expected(table_name)
          LEFT JOIN pg_namespace n ON n.nspname = 'customer_paper'
          LEFT JOIN pg_class c
            ON c.relnamespace = n.oid
           AND c.relname = expected.table_name
           AND c.relkind IN ('r', 'p')
         ORDER BY expected.table_name
    LOOP
        IF relation_row.relation_oid IS NULL THEN
            RAISE EXCEPTION
                'customer_paper.% is missing; refusing incomplete identity sequence repair',
                relation_row.table_name;
        END IF;
        IF relation_row.table_owner <> current_user
           AND NOT COALESCE(caller_is_superuser, false) THEN
            RAISE EXCEPTION
                'identity sequence repair must run as owner of customer_paper.% (current role: %); refusing an RLS-filtered tenant scan',
                relation_row.table_name, current_user;
        END IF;
        IF relation_row.relforcerowsecurity THEN
            EXECUTE format(
                'ALTER TABLE customer_paper.%I NO FORCE ROW LEVEL SECURITY',
                relation_row.table_name
            );
            forced_tables := array_append(forced_tables, relation_row.table_name);
        END IF;
    END LOOP;

    SELECT GREATEST(
        COALESCE((SELECT MAX(customer_id) FROM customer_paper.accounts), 0),
        COALESCE((SELECT MAX(customer_id) FROM customer_paper.journals), 0),
        COALESCE((SELECT MAX(customer_id) FROM customer_paper.journal_lines), 0),
        COALESCE((SELECT MAX(customer_id) FROM customer_paper.orders), 0),
        COALESCE((SELECT MAX(customer_id) FROM customer_paper.fills), 0),
        COALESCE((SELECT MAX(customer_id) FROM customer_paper.order_events), 0),
        COALESCE((SELECT MAX(customer_id) FROM customer_paper.position_events), 0),
        COALESCE((SELECT MAX(customer_id) FROM customer_paper.equity_snapshots), 0),
        COALESCE((SELECT MAX(customer_id) FROM customer_paper.workspace_preferences), 0)
    )
      INTO legacy_tenant_max;

    SELECT COALESCE(MAX(customer_id), 0)
      INTO identity_max
      FROM customer_paper.identities;

    -- Restore exactly the tables that were FORCE RLS before the scan. RLS remains
    -- ENABLED throughout; the temporary owner exemption is never committed alone.
    FOREACH tenant_table_name IN ARRAY forced_tables LOOP
        EXECUTE format(
            'ALTER TABLE customer_paper.%I FORCE ROW LEVEL SECURITY',
            tenant_table_name
        );
    END LOOP;

    SELECT CASE WHEN is_called THEN last_value ELSE last_value - 1 END
      INTO sequence_high_water
      FROM customer_paper.identities_customer_id_seq;

    IF GREATEST(legacy_tenant_max, identity_max, sequence_high_water) >= 9223372036854775807 THEN
        RAISE EXCEPTION 'customer paper tenant ID space is exhausted; refusing to allocate another identity';
    END IF;

    next_customer_id := GREATEST(
        legacy_tenant_max, identity_max, sequence_high_water
    ) + 1;
    PERFORM setval(
        'customer_paper.identities_customer_id_seq'::regclass,
        next_customer_id,
        false
    );
END
$atlas_paper_identity_sequence_sync$;


ALTER TABLE customer_paper.identities ENABLE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.identities FORCE ROW LEVEL SECURITY;

REVOKE ALL PRIVILEGES ON TABLE customer_paper.identities FROM PUBLIC;
DO $atlas_paper_identity_acl$
DECLARE
    role_name text;
BEGIN
    FOREACH role_name IN ARRAY ARRAY[
        'anon', 'authenticated', 'service_role', 'atlas_paper_reader'
    ] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            EXECUTE format(
                'REVOKE ALL PRIVILEGES ON TABLE customer_paper.identities FROM %I',
                role_name
            );
        END IF;
    END LOOP;
END
$atlas_paper_identity_acl$;

GRANT SELECT, INSERT ON TABLE customer_paper.identities TO atlas_customer_paper;

REVOKE ALL PRIVILEGES ON SEQUENCE customer_paper.identities_customer_id_seq FROM PUBLIC;
DO $atlas_paper_identity_sequence_acl$
DECLARE
    role_name text;
BEGIN
    FOREACH role_name IN ARRAY ARRAY[
        'anon', 'authenticated', 'service_role', 'atlas_paper_reader'
    ] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            EXECUTE format(
                'REVOKE ALL PRIVILEGES ON SEQUENCE customer_paper.identities_customer_id_seq FROM %I',
                role_name
            );
        END IF;
    END LOOP;
END
$atlas_paper_identity_sequence_acl$;
GRANT USAGE, SELECT ON SEQUENCE customer_paper.identities_customer_id_seq TO atlas_customer_paper;

DROP POLICY IF EXISTS customer_paper_identity_owner ON customer_paper.identities;
CREATE POLICY customer_paper_identity_owner ON customer_paper.identities
    FOR ALL TO atlas_customer_paper
    USING (
        auth_user_id =
        (NULLIF((SELECT current_setting('app.auth_user_id'::text, true) AS current_setting), ''::text))::uuid
    )
    WITH CHECK (
        auth_user_id =
        (NULLIF((SELECT current_setting('app.auth_user_id'::text, true) AS current_setting), ''::text))::uuid
    );

DROP TRIGGER IF EXISTS trg_customer_paper_identities_immutable ON customer_paper.identities;
CREATE TRIGGER trg_customer_paper_identities_immutable
    BEFORE UPDATE OR DELETE ON customer_paper.identities
    FOR EACH ROW EXECUTE FUNCTION customer_paper.reject_mutation();
