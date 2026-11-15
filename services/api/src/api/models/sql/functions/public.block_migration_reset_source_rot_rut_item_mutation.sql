CREATE FUNCTION public.block_migration_reset_source_rot_rut_item_mutation() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_old_request_id uuid;
  v_new_request_id uuid;
BEGIN
  IF TG_OP IN ('UPDATE', 'DELETE') THEN
    v_old_request_id := OLD.request_id;
  END IF;
  IF TG_OP IN ('INSERT', 'UPDATE') THEN
    v_new_request_id := NEW.request_id;
  END IF;

  IF EXISTS (
    SELECT 1
    FROM public.rot_rut_payout_requests request
    JOIN public.company_migration_resets reset
      ON reset.source_company_id = request.company_id
    WHERE request.id IN (v_old_request_id, v_new_request_id)
  ) THEN
    RAISE EXCEPTION 'Archived migration reset source records are immutable';
  END IF;

  IF TG_OP = 'DELETE' THEN
    RETURN OLD;
  END IF;
  RETURN NEW;
END;
$$;
