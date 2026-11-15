CREATE FUNCTION public.strip_inbound_mail_pii_from_processing_history() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'public'
    AS $$
BEGIN
  IF NEW.event_type IN ('RateLimitedDropped', 'AttachmentsTruncated', 'InboundMailReceived')
     AND jsonb_typeof(NEW.payload) = 'object'
  THEN
    NEW.payload := NEW.payload - 'from' - 'subject' - 'recipients' - 'to';
  END IF;
  RETURN NEW;
END;
$$;
