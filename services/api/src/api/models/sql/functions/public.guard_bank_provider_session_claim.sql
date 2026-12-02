CREATE FUNCTION public.guard_bank_provider_session_claim() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE v_session record;
BEGIN
  IF TG_OP = 'UPDATE' AND NEW.session_id IS NOT DISTINCT FROM OLD.session_id
    AND NEW.status IS NOT DISTINCT FROM OLD.status
    AND NEW.aggregator IS NOT DISTINCT FROM OLD.aggregator THEN RETURN NEW; END IF;
  FOR v_session IN SELECT DISTINCT namespace, session_id FROM (VALUES
    (CASE WHEN TG_OP <> 'INSERT' THEN public.bank_session_namespace(OLD.aggregator) END,
      CASE WHEN TG_OP <> 'INSERT' THEN OLD.session_id END),
    (CASE WHEN TG_OP <> 'DELETE' THEN public.bank_session_namespace(NEW.aggregator) END,
      CASE WHEN TG_OP <> 'DELETE' THEN NEW.session_id END)
  ) candidates(namespace, session_id) WHERE session_id IS NOT NULL ORDER BY namespace, session_id LOOP
    PERFORM public.lock_bank_provider_session(v_session.namespace,v_session.session_id);
  END LOOP;
  IF TG_OP <> 'DELETE' AND NEW.session_id IS NOT NULL AND NEW.status <> 'revoked'
    AND EXISTS(SELECT 1 FROM public.bank_session_revocations
      WHERE provider = public.bank_session_namespace(NEW.aggregator) AND session_id = NEW.session_id) THEN
    RAISE EXCEPTION 'BANK_SESSION_REVOCATION_STARTED' USING ERRCODE = 'PT409';
  END IF;
  IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
  RETURN NEW;
END;
$$;
