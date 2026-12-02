CREATE FUNCTION public.write_audit_log() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    AS $$
DECLARE
  v_user_id     uuid;
  v_company_id  uuid;
  v_action      text;
  v_old_state   jsonb;
  v_new_state   jsonb;
  v_record_id   uuid;
  v_desc        text;
  v_session     uuid;
  v_actor_type  text;
  v_actor_label text;
  v_request     record;
BEGIN
  -- Sandbox teardown (cleanup_sandbox_user) deletes the company row itself;
  -- audit rows inserted mid-cascade would reference the vanishing company
  -- and violate audit_log_company_id_fkey. The flag is transaction-local and
  -- only set after the RPC's is_sandbox check.
  IF current_setting('gnubok.sandbox_cleanup', true) = 'true' THEN
    IF TG_OP = 'DELETE' THEN
      RETURN OLD;
    END IF;
    RETURN NEW;
  END IF;

  IF TG_OP = 'DELETE' THEN
    v_old_state := to_jsonb(OLD);
    v_new_state := NULL;
    v_record_id := OLD.id;
    v_user_id := (v_old_state->>'user_id')::uuid;
    v_company_id := (v_old_state->>'company_id')::uuid;
    v_action := 'DELETE';
    v_desc := 'Deleted ' || TG_TABLE_NAME || ' record';
  ELSIF TG_OP = 'INSERT' THEN
    v_old_state := NULL;
    v_new_state := to_jsonb(NEW);
    v_record_id := NEW.id;
    v_user_id := (v_new_state->>'user_id')::uuid;
    v_company_id := (v_new_state->>'company_id')::uuid;
    v_action := 'INSERT';
    v_desc := 'Created ' || TG_TABLE_NAME || ' record';
  ELSIF TG_OP = 'UPDATE' THEN
    v_old_state := to_jsonb(OLD);
    v_new_state := to_jsonb(NEW);
    v_record_id := COALESCE(NEW.id, OLD.id);
    v_user_id := COALESCE((v_new_state->>'user_id')::uuid, (v_old_state->>'user_id')::uuid);
    v_company_id := COALESCE((v_new_state->>'company_id')::uuid, (v_old_state->>'company_id')::uuid);
    v_action := 'UPDATE';
    v_desc := 'Updated ' || TG_TABLE_NAME || ' record';

    IF TG_TABLE_NAME = 'journal_entries' THEN
      IF OLD.status = 'draft' AND NEW.status = 'posted' THEN
        v_action := 'COMMIT';
        v_desc := 'Committed journal entry ' || NEW.voucher_series || NEW.voucher_number;
      ELSIF OLD.status = 'posted' AND NEW.status = 'reversed' THEN
        v_action := 'REVERSE';
        v_desc := 'Reversed journal entry ' || OLD.voucher_series || OLD.voucher_number;
      END IF;
    END IF;

    IF TG_TABLE_NAME = 'fiscal_periods' THEN
      IF (OLD.locked_at IS NULL AND NEW.locked_at IS NOT NULL) THEN
        v_action := 'LOCK_PERIOD';
        v_desc := 'Locked fiscal period "' || NEW.name || '"';
      ELSIF (NOT OLD.is_closed AND NEW.is_closed) THEN
        v_action := 'CLOSE_PERIOD';
        v_desc := 'Closed fiscal period "' || NEW.name || '"';
      END IF;
    END IF;

    -- A party that becomes a person drops its org number, which was a
    -- personnummer (link_party_on_role_write): the trail records that it was
    -- set, never the value.
    IF TG_TABLE_NAME = 'parties'
       AND v_new_state->>'kind' = 'person'
       AND v_new_state->>'org_number' IS NULL
       AND v_old_state->>'org_number' IS NOT NULL THEN
      v_old_state := (v_old_state - 'org_number') || jsonb_build_object('org_number_set', true);
    END IF;
  END IF;

  -- A bank row whose booking moved (audit_transactions_anchor, #2407): the
  -- trail keeps what names the row and its booking, never the
  -- counterparty's identity (org number, which is a personnummer for an
  -- individual, IBAN, account) or the enrichment payload. audit_log cannot
  -- be erased, so a column that is not on this list never enters it.
  IF TG_TABLE_NAME = 'transactions' THEN
    SELECT jsonb_object_agg(e.key, e.value) INTO v_old_state
      FROM jsonb_each(v_old_state) e
     WHERE e.key = ANY (ARRAY['id', 'company_id', 'user_id', 'cash_account_id', 'date',
                              'description', 'amount', 'currency', 'journal_entry_id']);
    SELECT jsonb_object_agg(e.key, e.value) INTO v_new_state
      FROM jsonb_each(v_new_state) e
     WHERE e.key = ANY (ARRAY['id', 'company_id', 'user_id', 'cash_account_id', 'date',
                              'description', 'amount', 'currency', 'journal_entry_id']);
  END IF;

  -- WHO. The person: the session's user (#126); without a session, the
  -- person a service-role request acts for (service_request_actor); without
  -- either, the row's user_id, its owner or creator, as before. The
  -- credential: the one the RPC this runs in was handed, else the request's,
  -- else 'user'.
  v_actor_type := app.actor_type();
  v_actor_label := app.actor_label();
  v_session := app.current_user_id();
  IF v_session IS NOT NULL THEN
    v_user_id := v_session;
  ELSE
    SELECT r.user_id, r.actor_type, r.actor_label INTO v_request
      FROM public.service_request_actor() r;
    v_user_id := COALESCE(v_request.user_id, v_user_id);
    IF v_actor_type IS NULL AND v_request.actor_type IS NOT NULL THEN
      v_actor_type := v_request.actor_type;
      v_actor_label := v_request.actor_label;
    END IF;
  END IF;

  INSERT INTO public.audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description, actor_type, actor_label)
  VALUES (
    v_user_id, v_company_id, v_action, TG_TABLE_NAME, v_record_id, v_user_id, v_old_state, v_new_state, v_desc,
    COALESCE(v_actor_type, 'user'),
    v_actor_label
  );

  IF TG_OP = 'DELETE' THEN
    RETURN OLD;
  END IF;
  RETURN NEW;
END;
$$;
