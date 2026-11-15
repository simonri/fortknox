CREATE FUNCTION public.invoice_delivery_recipient_statuses_valid(p_statuses jsonb, p_to_addresses text[], p_cc_addresses text[]) RETURNS boolean
    LANGUAGE plpgsql IMMUTABLE
    SET search_path TO 'pg_catalog', 'public'
    AS $_$
DECLARE
  recipient_reference text;
  recipient_outcome jsonb;
  status_at_text text;
BEGIN
  IF p_statuses IS NULL OR jsonb_typeof(p_statuses) <> 'object' THEN
    RETURN false;
  END IF;

  FOR recipient_reference, recipient_outcome IN
    SELECT entry.key, entry.value
    FROM jsonb_each(p_statuses) AS entry
  LOOP
    IF recipient_reference !~ '^(to|cc):[1-9][0-9]*$'
      OR jsonb_typeof(recipient_outcome) <> 'object'
      OR NOT recipient_outcome ? 'status'
      OR NOT recipient_outcome ? 'status_at'
      OR (recipient_outcome - 'status' - 'status_at') <> '{}'::jsonb
      OR jsonb_typeof(recipient_outcome -> 'status') <> 'string'
      OR jsonb_typeof(recipient_outcome -> 'status_at') <> 'string'
      OR recipient_outcome ->> 'status' NOT IN (
        'delayed', 'delivered', 'complained', 'bounced', 'failed', 'suppressed'
      )
    THEN
      RETURN false;
    END IF;

    IF recipient_reference LIKE 'to:%'
      AND NOT EXISTS (
        SELECT 1
        FROM generate_subscripts(p_to_addresses, 1) AS positions(position)
        WHERE recipient_reference = 'to:' || positions.position
      )
    THEN
      RETURN false;
    END IF;

    IF recipient_reference LIKE 'cc:%'
      AND NOT EXISTS (
        SELECT 1
        FROM generate_subscripts(p_cc_addresses, 1) AS positions(position)
        WHERE recipient_reference = 'cc:' || positions.position
      )
    THEN
      RETURN false;
    END IF;

    status_at_text := recipient_outcome ->> 'status_at';
    IF status_at_text !~ '^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$' THEN
      RETURN false;
    END IF;

    BEGIN
      PERFORM status_at_text::timestamptz;
    EXCEPTION WHEN datetime_field_overflow OR invalid_datetime_format THEN
      RETURN false;
    END;
  END LOOP;

  RETURN true;
END;
$_$;
