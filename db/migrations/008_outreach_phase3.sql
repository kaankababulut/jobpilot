-- Migration 008: outreach phase 3 (Telegram approval cards, frozen drafts, bounces, owner-set domains).
-- Never edit a migration that has been applied: databases that recorded it won't run it again.
--
-- Why frozen drafts: the honesty check runs once, before the INSERT, and honesty_ok records its verdict on
-- exactly that text. If the subject, body or address could change afterwards, an approve on Telegram would
-- approve a text nobody checked. So the trigger is deny-by-default: it compares the whole row as jsonb and
-- refuses any change except to telegram_sent_at (when the card went out, so it's sent once) and profile_id.
-- Every other column, including ones a later migration adds, is frozen unless that migration says otherwise.
-- An edit is a new draft (or the final text of a CLI decision, which re-runs the check in code).
-- Why length CHECKs: Telegram cards and the mail are built from these columns; the code caps a body at 1200
-- chars and a subject at 80, and the database refuses anything far beyond that as a backstop.
-- Why 'bounced': a bounce is not a reply from the company. The outreach_status view already passes r.kind
-- through as the status, so a bounced send shows as 'bounced' without changing the view.
-- Why a column grant: the owner sends a missing domain through the bot (/domain), so jobpilot_feedback may
-- set domain, domain_source and updated_at, and nothing else: not the name, the dedupe key or opted_out.
-- A column grant can't say "only if it was empty", so companies_bot_domain_guard adds that: as the bot, a
-- domain can only be filled in where there was none, and only as 'owner'. A wrong or replayed /domain can't
-- redirect mail for a company that already has a domain, or wipe it; corrections go through the CLI.

ALTER TABLE outreach_drafts ADD COLUMN telegram_sent_at TIMESTAMPTZ;

-- named, so a later migration can drop them by name instead of guessing Postgres's generated one
ALTER TABLE outreach_drafts ADD CONSTRAINT outreach_drafts_length_check
    CHECK (char_length(subject) <= 120 AND char_length(body) <= 2000);
ALTER TABLE outreach_decisions ADD CONSTRAINT outreach_decisions_length_check
    CHECK (char_length(COALESCE(final_subject, '')) <= 120 AND char_length(COALESCE(final_body, '')) <= 2000);

CREATE FUNCTION outreach_drafts_frozen() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  -- jsonb compares values, so a no-op write (or reordered keys inside honesty_issues) isn't a change
  IF (to_jsonb(NEW) - 'telegram_sent_at' - 'profile_id') IS DISTINCT FROM (to_jsonb(OLD) - 'telegram_sent_at' - 'profile_id') THEN
    RAISE EXCEPTION 'outreach_drafts % is frozen; write a new draft instead', OLD.id;
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER outreach_drafts_frozen BEFORE UPDATE ON outreach_drafts
    FOR EACH ROW EXECUTE FUNCTION outreach_drafts_frozen();

-- 007 left this CHECK unnamed; outreach_replies_kind_check is the name Postgres generated for it
ALTER TABLE outreach_replies DROP CONSTRAINT outreach_replies_kind_check,
    ADD CONSTRAINT outreach_replies_kind_check CHECK (kind IN ('replied', 'interview', 'rejected', 'bounced'));

GRANT UPDATE (domain, domain_source, updated_at) ON companies TO jobpilot_feedback;

-- current_user, not pg_has_role: on PG16+ the admin that creates roles is implicitly a member of them, so a
-- membership test would also lock out the owner's own corrections. Not SECURITY DEFINER, so current_user
-- is the role that ran the UPDATE (after SET ROLE, the bot's role).
CREATE FUNCTION companies_bot_domain_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF current_user = 'jobpilot_feedback'
     AND NOT (OLD.domain IS NULL AND NEW.domain IS NOT NULL AND NEW.domain_source = 'owner') THEN
    RAISE EXCEPTION 'companies %: the bot may only fill in a missing domain as owner', OLD.id;
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER companies_bot_domain_guard BEFORE UPDATE ON companies
    FOR EACH ROW EXECUTE FUNCTION companies_bot_domain_guard();
