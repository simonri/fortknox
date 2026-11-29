CREATE FUNCTION public.collection_settlement_shape_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'UPDATE' THEN
    IF NEW.company_id <> OLD.company_id OR NEW.connection_id <> OLD.connection_id
       OR NEW.provider_settlement_ref <> OLD.provider_settlement_ref
       OR NEW.amount <> OLD.amount OR NEW.payment_date <> OLD.payment_date OR NEW.currency <> OLD.currency THEN
      RAISE EXCEPTION 'A settlement keeps its company, connection, reference, amount, date and currency'
        USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM public.collection_connections c WHERE c.id = NEW.connection_id AND c.company_id = NEW.company_id
  ) THEN
    RAISE EXCEPTION 'A settlement must belong to a collections connection of the same company'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;
