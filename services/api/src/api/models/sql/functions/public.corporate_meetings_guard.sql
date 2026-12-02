CREATE FUNCTION public.corporate_meetings_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF pg_trigger_depth() > 1 OR current_setting('gnubok.allow_delete', true) = 'true' THEN
    IF TG_OP = 'DELETE' THEN
      RETURN OLD;
    END IF;
    RETURN NEW;
  END IF;

  IF TG_OP = 'INSERT' THEN
    IF NEW.status <> 'draft' OR NEW.sequence_number IS NOT NULL OR NEW.signing_request_id IS NOT NULL
       OR NEW.signed_document_id IS NOT NULL THEN
      RAISE EXCEPTION 'CORPORATE_MEETING_LOCKED: a meeting starts as an unnumbered draft' USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
  END IF;

  IF TG_OP = 'DELETE' THEN
    IF OLD.status <> 'draft' THEN
      RAISE EXCEPTION 'CORPORATE_MEETING_LOCKED: held or signed minutes are kept' USING ERRCODE = '55000';
    END IF;
    RETURN OLD;
  END IF;

  IF NEW.company_id <> OLD.company_id OR NEW.organ <> OLD.organ
     OR NEW.created_by IS DISTINCT FROM OLD.created_by OR NEW.created_at <> OLD.created_at THEN
    RAISE EXCEPTION 'CORPORATE_MEETING_LOCKED: the company and body of a meeting never change' USING ERRCODE = '55000';
  END IF;

  -- Signed: the minutes are the record. Only a signed copy still being
  -- sealed is filled in, once.
  IF OLD.status = 'signed' THEN
    IF ROW(NEW.kind, NEW.sequence_number, NEW.meeting_date, NEW.meeting_time, NEW.place, NEW.is_digital,
           NEW.chair_party_id, NEW.secretary_party_id, NEW.adjuster_party_ids, NEW.kallelse_date,
           NEW.kallelse_method, NEW.fiscal_period_id, NEW.voting_list, NEW.attendees, NEW.notes, NEW.status,
           NEW.held_at, NEW.signed_at, NEW.signature_names, NEW.minutes_document_id, NEW.signing_request_id)
       IS DISTINCT FROM
       ROW(OLD.kind, OLD.sequence_number, OLD.meeting_date, OLD.meeting_time, OLD.place, OLD.is_digital,
           OLD.chair_party_id, OLD.secretary_party_id, OLD.adjuster_party_ids, OLD.kallelse_date,
           OLD.kallelse_method, OLD.fiscal_period_id, OLD.voting_list, OLD.attendees, OLD.notes, OLD.status,
           OLD.held_at, OLD.signed_at, OLD.signature_names, OLD.minutes_document_id, OLD.signing_request_id)
       OR (OLD.signed_document_id IS NOT NULL AND NEW.signed_document_id IS DISTINCT FROM OLD.signed_document_id) THEN
      RAISE EXCEPTION 'CORPORATE_MEETING_LOCKED: signed minutes never change' USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
  END IF;

  IF NEW.sequence_number IS DISTINCT FROM OLD.sequence_number THEN
    RAISE EXCEPTION 'CORPORATE_MEETING_LOCKED: the minutes number is given when the meeting is held' USING ERRCODE = '55000';
  END IF;

  -- Out for BankID signing: the content is what the signers see.
  IF OLD.signing_request_id IS NOT NULL THEN
    IF ROW(NEW.kind, NEW.meeting_date, NEW.meeting_time, NEW.place, NEW.is_digital, NEW.chair_party_id,
           NEW.secretary_party_id, NEW.adjuster_party_ids, NEW.kallelse_date, NEW.kallelse_method,
           NEW.fiscal_period_id, NEW.voting_list, NEW.attendees, NEW.notes, NEW.held_at, NEW.minutes_document_id)
       IS DISTINCT FROM
       ROW(OLD.kind, OLD.meeting_date, OLD.meeting_time, OLD.place, OLD.is_digital, OLD.chair_party_id,
           OLD.secretary_party_id, OLD.adjuster_party_ids, OLD.kallelse_date, OLD.kallelse_method,
           OLD.fiscal_period_id, OLD.voting_list, OLD.attendees, OLD.notes, OLD.held_at, OLD.minutes_document_id)
       OR NOT (
         (NEW.status = 'signed' AND NEW.signing_request_id IS NOT DISTINCT FROM OLD.signing_request_id)
         OR (NEW.status = OLD.status AND NEW.signing_request_id IS NULL)
       ) THEN
      RAISE EXCEPTION 'CORPORATE_MEETING_LOCKED: the minutes are out for signing' USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
  END IF;

  IF NEW.status = 'draft' AND OLD.status <> 'draft' THEN
    RAISE EXCEPTION 'CORPORATE_MEETING_LOCKED: a held meeting does not go back to draft' USING ERRCODE = '55000';
  END IF;
  IF NEW.status = 'signed' AND OLD.status <> 'held' THEN
    RAISE EXCEPTION 'CORPORATE_MEETING_NOT_HELD: a meeting is held before its minutes are signed' USING ERRCODE = '55000';
  END IF;
  IF NEW.signing_request_id IS NOT NULL AND NEW.status <> 'held' THEN
    RAISE EXCEPTION 'CORPORATE_MEETING_NOT_HELD: only the minutes of a held meeting go out for signing' USING ERRCODE = '55000';
  END IF;

  -- Held: a board meeting takes the company's next minutes number.
  IF OLD.status = 'draft' AND NEW.status = 'held' AND NEW.organ = 'styrelse' THEN
    PERFORM pg_advisory_xact_lock(hashtextextended('corporate_meetings_number:' || NEW.company_id::text, 0));
    SELECT coalesce(max(m.sequence_number), 0) + 1
      INTO NEW.sequence_number
      FROM public.corporate_meetings m
     WHERE m.company_id = NEW.company_id
       AND m.organ = 'styrelse';
  END IF;
  RETURN NEW;
END;
$$;
