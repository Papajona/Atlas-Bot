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

ALTER FUNCTION public.atlas_sync_email_confirmation_claim() OWNER TO postgres;
REVOKE ALL ON FUNCTION public.atlas_sync_email_confirmation_claim() FROM PUBLIC;

DROP TRIGGER IF EXISTS trg_atlas_sync_email_confirmation_claim ON auth.users;
CREATE TRIGGER trg_atlas_sync_email_confirmation_claim
BEFORE INSERT OR UPDATE OF email_confirmed_at, raw_app_meta_data
ON auth.users
FOR EACH ROW
EXECUTE FUNCTION public.atlas_sync_email_confirmation_claim();

-- Backfill existing Auth users without changing any unrelated app_metadata.
UPDATE auth.users
SET raw_app_meta_data = jsonb_set(
    COALESCE(raw_app_meta_data, '{}'::jsonb),
    '{atlas_email_confirmed}',
    to_jsonb(email_confirmed_at IS NOT NULL),
    true
)
WHERE raw_app_meta_data ->> 'atlas_email_confirmed'
    IS DISTINCT FROM (email_confirmed_at IS NOT NULL)::text;
