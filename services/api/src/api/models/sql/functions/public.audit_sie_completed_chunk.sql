CREATE FUNCTION public.audit_sie_completed_chunk() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE v_job public.sie_imports;
BEGIN
  IF NEW.phase NOT IN ('vouchers','finalize') OR NEW.state <> 'completed' OR OLD.state = 'completed' THEN RETURN NEW; END IF;
  SELECT * INTO v_job FROM public.sie_imports WHERE id=NEW.import_id AND company_id=NEW.company_id;
  IF v_job.audit_mode <> 'chunk' THEN RETURN NEW; END IF;
  INSERT INTO public.audit_log(user_id,company_id,actor_id,actor_type,actor_label,action,table_name,record_id,new_state,description)
    VALUES(coalesce(v_job.execution_actor_id,v_job.user_id),NEW.company_id,
      coalesce(v_job.execution_actor_id,v_job.user_id),
      coalesce(app.actor_type(), 'user'),
      app.actor_label(),'COMMIT','sie_import_chunks',NEW.id,
      jsonb_build_object('import_id',NEW.import_id,'phase',NEW.phase,'chunk_no',NEW.chunk_no,
        'payload_hash',NEW.payload_hash,'registered_at',NEW.completed_at,'entries',NEW.result->'inserted_entries'),
      'SIE import chunk committed with durable entry identities');
  RETURN NEW;
END;
$$;
