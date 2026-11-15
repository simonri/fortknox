CREATE FUNCTION public.webhooks_verification_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  -- 1. A new URL is a new endpoint: whatever the statement set, the handshake
  --    starts over and no grace carries across.
  IF TG_OP = 'UPDATE' AND NEW.webhook_url IS DISTINCT FROM OLD.webhook_url THEN
    NEW.verified_at := NULL;
    NEW.verification_grace_ends_at := NULL;
    NEW.verification_attempts := 0;
    NEW.verification_last_attempt_at := NULL;
    NEW.verification_last_error := NULL;
    NEW.verification_next_attempt_at := now();
    RETURN NEW;
  END IF;

  -- 2. Verification state is recorded by the handshake, never by a client.
  IF current_user IN ('anon', 'authenticated') THEN
    IF TG_OP = 'INSERT' THEN
      IF NEW.verified_at IS NOT NULL OR NEW.verification_grace_ends_at IS NOT NULL THEN
        RAISE EXCEPTION 'webhook verification state is recorded by the verification handshake, not by clients'
          USING ERRCODE = 'insufficient_privilege';
      END IF;
    ELSIF (NEW.verified_at, NEW.verification_grace_ends_at, NEW.verification_attempts,
           NEW.verification_last_attempt_at, NEW.verification_last_error,
           NEW.verification_next_attempt_at)
          IS DISTINCT FROM
          (OLD.verified_at, OLD.verification_grace_ends_at, OLD.verification_attempts,
           OLD.verification_last_attempt_at, OLD.verification_last_error,
           OLD.verification_next_attempt_at) THEN
      RAISE EXCEPTION 'webhook verification state is recorded by the verification handshake, not by clients'
        USING ERRCODE = 'insufficient_privilege';
    END IF;
  END IF;

  RETURN NEW;
END;
$$;
