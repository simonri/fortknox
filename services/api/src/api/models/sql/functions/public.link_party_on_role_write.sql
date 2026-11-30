CREATE FUNCTION public.link_party_on_role_write() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_is_person boolean := false;
  v_org text;
  v_kind text;
  v_party_org text;
  v_merged uuid;
BEGIN
  IF NEW.company_id IS NULL OR nullif(btrim(coalesce(NEW.name, '')), '') IS NULL THEN
    RETURN NEW;
  END IF;

  -- The party was deleted and the foreign key cleared the link (ON DELETE
  -- SET NULL arrives here as an UPDATE): keep it cleared.
  IF TG_OP = 'UPDATE' AND NEW.party_id IS NULL AND OLD.party_id IS NOT NULL
     AND NOT EXISTS (SELECT 1 FROM public.parties p WHERE p.id = OLD.party_id) THEN
    RETURN NEW;
  END IF;

  IF TG_TABLE_NAME = 'customers' THEN
    v_is_person := (NEW.customer_type = 'individual');
  END IF;
  v_org := CASE WHEN v_is_person THEN NULL ELSE public.normalize_org_number(NEW.org_number) END;
  v_kind := CASE WHEN v_is_person THEN 'person' ELSE 'company' END;

  -- Already linked: keep the link unless the org number now points at a
  -- different live party (the user corrected it). A party without an org
  -- number simply learns it.
  IF NEW.party_id IS NOT NULL THEN
    SELECT p.org_number, p.merged_into INTO v_party_org, v_merged
    FROM public.parties p
    WHERE p.id = NEW.party_id AND p.company_id = NEW.company_id;
    IF NOT FOUND THEN
      -- A party of another company: the composite foreign key would refuse
      -- it too; refusing here keeps the error the same on every path.
      RAISE EXCEPTION 'party % is not a party of this company', NEW.party_id USING ERRCODE = '23503';
    END IF;
    IF v_merged IS NOT NULL THEN
      -- Linked to a merged party: follow the chain to the survivor.
      NEW.party_id := public.canonical_party_id(NEW.party_id);
      SELECT p.org_number INTO v_party_org FROM public.parties p WHERE p.id = NEW.party_id;
    END IF;
    IF v_org IS NOT NULL AND v_party_org IS NULL THEN
      UPDATE public.parties p SET org_number = v_org
      WHERE p.id = NEW.party_id
        AND NOT EXISTS (SELECT 1 FROM public.parties q WHERE q.company_id = NEW.company_id AND q.org_number = v_org AND q.merged_into IS NULL AND q.id <> NEW.party_id);
      RETURN NEW;
    ELSIF v_org IS NOT NULL AND v_party_org <> v_org THEN
      NEW.party_id := NULL;
    ELSIF v_is_person AND v_party_org IS NOT NULL THEN
      -- A private person has no org number: the party drops the one it got
      -- while the card was a business, unless a business card or a supplier
      -- still uses it. Before an UPDATE this row still reads as it was, so
      -- it is left out of the check.
      UPDATE public.parties p SET org_number = NULL, kind = 'person'
      WHERE p.id = NEW.party_id
        AND NOT EXISTS (SELECT 1 FROM public.customers c
                        WHERE c.party_id = NEW.party_id AND c.id <> NEW.id
                          AND c.customer_type IS DISTINCT FROM 'individual')
        AND NOT EXISTS (SELECT 1 FROM public.suppliers s WHERE s.party_id = NEW.party_id);
      RETURN NEW;
    ELSE
      RETURN NEW;
    END IF;
  END IF;

  NEW.party_id := public.ensure_party(NEW.company_id, NEW.user_id, NEW.name, v_org, v_kind, 'manual');
  RETURN NEW;
END;
$$;
