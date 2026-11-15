CREATE FUNCTION public.resume_invoice_completion_credentials() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NEW.provider='fortnox' AND NEW.credential_revision IS DISTINCT FROM OLD.credential_revision THEN
    UPDATE invoice_completion_work SET block_reason=NULL,blocked_revision=NULL,blocked_at=NULL,block_id=NULL,
      worker_id=NULL,lease_until=NULL,next_attempt_at=clock_timestamp()
    WHERE consent_id=NEW.consent_id AND block_reason='PROVIDER_AUTH_EXPIRED';
  END IF;
  RETURN NEW;
END $$;
