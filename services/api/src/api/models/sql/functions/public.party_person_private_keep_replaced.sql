CREATE FUNCTION public.party_person_private_keep_replaced() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NEW.personnummer_hmac IS NOT DISTINCT FROM OLD.personnummer_hmac
     AND NEW.birth_date IS NOT DISTINCT FROM OLD.birth_date
     AND NEW.foreign_id IS NOT DISTINCT FROM OLD.foreign_id
     AND NEW.address_line1 IS NOT DISTINCT FROM OLD.address_line1
     AND NEW.address_line2 IS NOT DISTINCT FROM OLD.address_line2
     AND NEW.postal_code IS NOT DISTINCT FROM OLD.postal_code
     AND NEW.city IS NOT DISTINCT FROM OLD.city
     AND NEW.country IS NOT DISTINCT FROM OLD.country THEN
    RETURN NEW;
  END IF;
  -- Filling in what was missing replaces nothing.
  IF OLD.personnummer_hmac IS NULL AND OLD.birth_date IS NULL AND OLD.foreign_id IS NULL
     AND OLD.address_line1 IS NULL AND OLD.address_line2 IS NULL AND OLD.postal_code IS NULL
     AND OLD.city IS NULL AND OLD.country IS NULL THEN
    RETURN NEW;
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM public.share_register_events e
     WHERE e.company_id = OLD.company_id
       AND (e.to_party_id = OLD.party_id OR e.from_party_id = OLD.party_id OR e.counterparty_party_id = OLD.party_id)
  ) THEN
    RETURN NEW;
  END IF;
  INSERT INTO public.party_person_private_history (
    company_id, party_id, personnummer_encrypted, personnummer_masked, birth_date, foreign_id,
    address_line1, address_line2, postal_code, city, country
  ) VALUES (
    OLD.company_id, OLD.party_id, OLD.personnummer_encrypted, OLD.personnummer_masked, OLD.birth_date, OLD.foreign_id,
    OLD.address_line1, OLD.address_line2, OLD.postal_code, OLD.city, OLD.country
  );
  RETURN NEW;
END;
$$;
