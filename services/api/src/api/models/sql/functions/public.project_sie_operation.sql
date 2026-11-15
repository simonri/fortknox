CREATE FUNCTION public.project_sie_operation() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NEW.job_state IS NULL THEN RETURN NEW; END IF;
  INSERT INTO public.operations(id,company_id,user_id,operation_type,status,params,progress,result,error,started_at,completed_at)
    VALUES(NEW.id,NEW.company_id,NEW.user_id,'import.sie',
      CASE NEW.job_state WHEN 'queued' THEN 'queued' WHEN 'completed' THEN 'succeeded' WHEN 'undone' THEN 'cancelled'
        WHEN 'failed' THEN 'failed' ELSE 'running' END,
      jsonb_build_object('import_id',NEW.id),
      jsonb_build_object('phase',NEW.job_state,'current',NEW.chunks_done,'total',NEW.chunks_total,'vouchers',NEW.transactions_count),
      NEW.job_result,CASE WHEN NEW.error_message IS NULL THEN NULL ELSE jsonb_build_object('message',NEW.error_message) END,
      CASE WHEN NEW.job_state = 'queued' THEN NULL ELSE now() END,
      CASE WHEN NEW.job_state IN ('completed','undone','failed') THEN now() ELSE NULL END)
    ON CONFLICT (id) DO UPDATE SET status = EXCLUDED.status,progress = EXCLUDED.progress,result = EXCLUDED.result,
      error = EXCLUDED.error,started_at = coalesce(operations.started_at,EXCLUDED.started_at),completed_at = EXCLUDED.completed_at
    WHERE operations.status NOT IN ('succeeded','failed','cancelled');
  RETURN NEW;
END;
$$;
