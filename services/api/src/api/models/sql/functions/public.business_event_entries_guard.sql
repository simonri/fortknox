CREATE FUNCTION public.business_event_entries_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_event_company uuid;
  v_entry_company uuid;
  v_entry_status  text;
BEGIN
  SELECT company_id INTO v_event_company
    FROM public.business_events
   WHERE id = NEW.business_event_id;
  IF v_event_company IS DISTINCT FROM NEW.company_id THEN
    RAISE EXCEPTION 'BUSINESS_EVENT_LINK_COMPANY_MISMATCH: business event % does not belong to company %',
      NEW.business_event_id, NEW.company_id
      USING ERRCODE = '23514';
  END IF;

  SELECT company_id, status INTO v_entry_company, v_entry_status
    FROM public.journal_entries
   WHERE id = NEW.journal_entry_id;
  IF v_entry_company IS DISTINCT FROM NEW.company_id THEN
    RAISE EXCEPTION 'BUSINESS_EVENT_LINK_COMPANY_MISMATCH: journal entry % does not belong to company %',
      NEW.journal_entry_id, NEW.company_id
      USING ERRCODE = '23514';
  END IF;

  -- Linked while it is drafted, never afterwards: history keeps no event it
  -- did not have when it was posted.
  IF v_entry_status IS DISTINCT FROM 'draft' THEN
    RAISE EXCEPTION 'BUSINESS_EVENT_LINK_NOT_DRAFT: journal entry % is %, an event links only to a draft verifikat',
      NEW.journal_entry_id, v_entry_status
      USING ERRCODE = '23514';
  END IF;

  RETURN NEW;
END;
$$;
