-- Derive a signed customer email-confirmation claim from Supabase Auth's
-- authoritative email_confirmed_at column. raw_app_meta_data is server-managed;
-- do not read user_metadata or any caller-editable profile field here.
CREATE OR REPLACE FUNCTION public.atlas_sync_email_confirmation_claim()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $atlas_email_confirmation_claim$
BEGIN
    NEW.raw_app_meta_data := jsonb_set(
        COALESCE(NEW.raw_app_meta_data, '{}'::jsonb),
        '{atlas_email_confirmed}',
        to_jsonb(NEW.email_confirmed_at IS NOT NULL),
        true
    );
    RETURN NEW;
END;
$atlas_email_confirmation_claim$;

REVOKE ALL ON FUNCTION public.atlas_sync_email_confirmation_claim() FROM PUBLIC;
DO $atlas_email_confirmation_claim_acl$
DECLARE
    role_name text;
BEGIN
    FOREACH role_name IN ARRAY ARRAY['anon', 'authenticated', 'service_role'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            EXECUTE format(
                'REVOKE ALL ON FUNCTION public.atlas_sync_email_confirmation_claim() FROM %I',
                role_name
            );
        END IF;
    END LOOP;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'supabase_auth_admin') THEN
        GRANT EXECUTE ON FUNCTION public.atlas_sync_email_confirmation_claim()
            TO supabase_auth_admin;
    END IF;
END
$atlas_email_confirmation_claim_acl$;

DROP TRIGGER IF EXISTS trg_atlas_sync_email_confirmation_claim ON auth.users;
CREATE TRIGGER trg_atlas_sync_email_confirmation_claim
BEFORE INSERT OR UPDATE OF email_confirmed_at, raw_app_meta_data
ON auth.users
FOR EACH ROW
EXECUTE FUNCTION public.atlas_sync_email_confirmation_claim();

-- Backfill existing Auth users without changing any unrelated app_metadata.
-- Compare JSON values, not extracted text: ->> makes JSON string "true"
-- indistinguishable from JSON boolean true and would skip the required repair.
UPDATE auth.users
SET raw_app_meta_data = jsonb_set(
    COALESCE(raw_app_meta_data, '{}'::jsonb),
    '{atlas_email_confirmed}',
    to_jsonb(email_confirmed_at IS NOT NULL),
    true
)
WHERE raw_app_meta_data -> 'atlas_email_confirmed'
    IS DISTINCT FROM to_jsonb(email_confirmed_at IS NOT NULL);
