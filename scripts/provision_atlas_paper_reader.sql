\set ON_ERROR_STOP on

-- Operator-only provisioning/repair for the dedicated paper-staging API.
-- Existing credentials are never rotated. Existing role attributes and memberships
-- are checked before its public-schema ACLs are reset to the app_state-only allowlist.
-- Never run without the separately approved backup/recovery evidence and target check.
BEGIN;

DO $guard$
DECLARE
    existing_role record;
BEGIN
    IF to_regclass('public.app_state') IS NULL THEN
        RAISE EXCEPTION 'required public.app_state table is missing';
    END IF;

    SELECT oid, rolcanlogin, rolsuper, rolcreaterole, rolcreatedb,
           rolreplication, rolbypassrls, rolinherit
      INTO existing_role
      FROM pg_roles
     WHERE rolname = 'atlas_paper_reader';

    IF FOUND THEN
        IF NOT existing_role.rolcanlogin
           OR existing_role.rolsuper
           OR existing_role.rolcreaterole
           OR existing_role.rolcreatedb
           OR existing_role.rolreplication
           OR NOT existing_role.rolbypassrls
           OR existing_role.rolinherit THEN
            RAISE EXCEPTION 'existing atlas_paper_reader has unsafe or unexpected role attributes; inspect manually';
        END IF;
        IF EXISTS (
            SELECT 1 FROM pg_auth_members
             WHERE member = existing_role.oid OR roleid = existing_role.oid
        ) THEN
            RAISE EXCEPTION 'existing atlas_paper_reader has role memberships; inspect manually';
        END IF;
    ELSE
        CREATE ROLE atlas_paper_reader
            LOGIN NOINHERIT BYPASSRLS
            NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
    END IF;
END
$guard$;

GRANT CONNECT ON DATABASE postgres TO atlas_paper_reader;

-- Reset stale direct grants before restoring the single-object allowlist. This also
-- removes historical SELECT on customer_profiles from an already provisioned reader.
REVOKE ALL PRIVILEGES ON SCHEMA public FROM atlas_paper_reader;
REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM atlas_paper_reader;
REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM atlas_paper_reader;
REVOKE ALL PRIVILEGES ON ALL FUNCTIONS IN SCHEMA public FROM atlas_paper_reader;

GRANT USAGE ON SCHEMA public TO atlas_paper_reader;
GRANT SELECT ON TABLE public.app_state TO atlas_paper_reader;

-- Defense in depth; table grants remain the authoritative write barrier.
ALTER ROLE atlas_paper_reader SET default_transaction_read_only = on;

DO $verify$
BEGIN
    IF NOT has_table_privilege('atlas_paper_reader', 'public.app_state', 'SELECT') THEN
        RAISE EXCEPTION 'atlas_paper_reader is missing required app_state SELECT';
    END IF;
    IF has_table_privilege('atlas_paper_reader', 'public.customer_profiles', 'SELECT') THEN
        RAISE EXCEPTION 'atlas_paper_reader retains forbidden customer_profiles access';
    END IF;
END
$verify$;

COMMIT;

SELECT r.rolname, r.rolcanlogin, r.rolsuper, r.rolcreaterole, r.rolcreatedb,
       r.rolreplication, r.rolbypassrls, r.rolinherit,
       has_schema_privilege(r.rolname, 'public', 'USAGE') AS public_usage,
       has_schema_privilege(r.rolname, 'public', 'CREATE') AS public_create,
       has_table_privilege(r.rolname, 'public.app_state', 'SELECT') AS read_app_state,
       has_table_privilege(r.rolname, 'public.app_state', 'INSERT') AS write_app_state,
       has_table_privilege(r.rolname, 'public.customer_profiles', 'SELECT') AS read_customer_profiles
FROM pg_roles r
WHERE r.rolname = 'atlas_paper_reader';
