CREATE FUNCTION public.guard_bank_provider_session_claim() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE v_session text;
BEGIN
  IF TG_OP = 'UPDATE' AND NEW.session_id IS NOT DISTINCT FROM OLD.session_id
    AND NEW.status IS NOT DISTINCT FROM OLD.status THEN RETURN NEW; END IF;
  FOR v_session IN SELECT DISTINCT session_id FROM unnest(ARRAY[
    CASE WHEN TG_OP <> 'INSERT' THEN OLD.session_id END,
    CASE WHEN TG_OP <> 'DELETE' THEN NEW.session_id END
  ]) session_id WHERE session_id IS NOT NULL ORDER BY session_id LOOP
    PERFORM public.lock_bank_provider_session('enablebanking',v_session);
  END LOOP;
  IF TG_OP <> 'DELETE' AND NEW.session_id IS NOT NULL AND NEW.status <> 'revoked'
    AND EXISTS(SELECT 1 FROM public.bank_session_revocations
      WHERE provider = 'enablebanking' AND session_id = NEW.session_id) THEN
    RAISE EXCEPTION 'BANK_SESSION_REVOCATION_STARTED' USING ERRCODE = 'PT409';
  END IF;
  IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
  RETURN NEW;
END;
$$;
