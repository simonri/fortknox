CREATE FUNCTION public.share_register_replay(p_company_id uuid, p_as_of date DEFAULT NULL::date) RETURNS SETOF public.share_register_range
    LANGUAGE plpgsql STABLE
    SET search_path TO 'public'
    AS $$
DECLARE
  v_state public.share_register_range[] := '{}'::public.share_register_range[];
  v_next public.share_register_range[];
  r public.share_register_range;
  v_last public.share_register_range;
  v_have boolean;
  ev record;
  v_cov bigint;
  v_lo bigint;
  v_hi bigint;
BEGIN
  FOR ev IN
    SELECT e.id, e.event_number, e.event_date, e.kind, e.share_class_id, e.to_share_class_id,
           e.from_party_id, e.to_party_id, e.range_start, e.range_end, e.ratio
      FROM public.share_register_events e
     WHERE e.company_id = p_company_id
       AND e.kind IN ('bildande', 'ingaende', 'nyemission', 'fondemission', 'overlatelse', 'indragning', 'omvandling', 'split', 'sammanlaggning')
       AND (p_as_of IS NULL OR e.event_date <= p_as_of)
       AND NOT EXISTS (
         SELECT 1 FROM public.share_register_events c
          WHERE c.company_id = e.company_id AND c.kind = 'rattelse' AND c.corrects_event_id = e.id)
     ORDER BY e.event_date, e.event_number
  LOOP
    IF ev.kind IN ('bildande', 'ingaende', 'nyemission', 'fondemission') THEN
      FOREACH r IN ARRAY v_state LOOP
        IF r.range_start <= ev.range_end AND ev.range_start <= r.range_end THEN
          RAISE EXCEPTION 'SHARE_REGISTER_RANGE_TAKEN: shares % to % are already held (entry %)',
            greatest(r.range_start, ev.range_start), least(r.range_end, ev.range_end), ev.event_number
            USING ERRCODE = 'check_violation';
        END IF;
      END LOOP;
      v_state := v_state || ROW(ev.share_class_id, ev.to_party_id, ev.range_start, ev.range_end)::public.share_register_range;
    ELSIF ev.kind IN ('overlatelse', 'indragning', 'omvandling') THEN
      v_next := '{}'::public.share_register_range[];
      v_cov := 0;
      FOREACH r IN ARRAY v_state LOOP
        IF r.range_end < ev.range_start OR r.range_start > ev.range_end THEN
          v_next := v_next || r;
        ELSE
          IF r.party_id IS DISTINCT FROM ev.from_party_id OR r.share_class_id IS DISTINCT FROM ev.share_class_id THEN
            RAISE EXCEPTION 'SHARE_REGISTER_NOT_HELD: shares % to % of that class are not held by the transferor on % (entry %)',
              ev.range_start, ev.range_end, ev.event_date, ev.event_number
              USING ERRCODE = 'check_violation';
          END IF;
          v_lo := greatest(r.range_start, ev.range_start);
          v_hi := least(r.range_end, ev.range_end);
          v_cov := v_cov + (v_hi - v_lo + 1);
          IF r.range_start < v_lo THEN
            v_next := v_next || ROW(r.share_class_id, r.party_id, r.range_start, v_lo - 1)::public.share_register_range;
          END IF;
          IF ev.kind = 'overlatelse' THEN
            v_next := v_next || ROW(r.share_class_id, ev.to_party_id, v_lo, v_hi)::public.share_register_range;
          ELSIF ev.kind = 'omvandling' THEN
            v_next := v_next || ROW(ev.to_share_class_id, r.party_id, v_lo, v_hi)::public.share_register_range;
          END IF;
          IF r.range_end > v_hi THEN
            v_next := v_next || ROW(r.share_class_id, r.party_id, v_hi + 1, r.range_end)::public.share_register_range;
          END IF;
        END IF;
      END LOOP;
      IF v_cov <> ev.range_end - ev.range_start + 1 THEN
        RAISE EXCEPTION 'SHARE_REGISTER_NOT_HELD: shares % to % are not all held by the transferor on % (entry %)',
          ev.range_start, ev.range_end, ev.event_date, ev.event_number
          USING ERRCODE = 'check_violation';
      END IF;
      v_state := v_next;
    ELSIF ev.kind = 'split' THEN
      v_next := '{}'::public.share_register_range[];
      FOREACH r IN ARRAY v_state LOOP
        v_next := v_next || ROW(r.share_class_id, r.party_id, (r.range_start - 1) * ev.ratio + 1, r.range_end * ev.ratio)::public.share_register_range;
      END LOOP;
      v_state := v_next;
    ELSIF ev.kind = 'sammanlaggning' THEN
      -- Join adjacent ranges of one holder and class first: alignment is a
      -- property of the holding, not of how it was put together.
      v_next := '{}'::public.share_register_range[];
      v_have := false;
      FOR r IN SELECT s.share_class_id, s.party_id, s.range_start, s.range_end
                 FROM unnest(v_state) AS s ORDER BY s.range_start LOOP
        IF v_have AND v_last.range_end + 1 = r.range_start
           AND v_last.party_id = r.party_id AND v_last.share_class_id = r.share_class_id THEN
          v_last.range_end := r.range_end;
        ELSE
          IF v_have THEN
            v_next := v_next || v_last;
          END IF;
          v_last := r;
          v_have := true;
        END IF;
      END LOOP;
      IF v_have THEN
        v_next := v_next || v_last;
      END IF;
      v_state := v_next;
      v_next := '{}'::public.share_register_range[];
      FOREACH r IN ARRAY v_state LOOP
        IF (r.range_start - 1) % ev.ratio <> 0 OR r.range_end % ev.ratio <> 0 THEN
          RAISE EXCEPTION 'SHARE_REGISTER_RATIO_MISALIGNED: shares % to % cannot be combined % to 1 (entry %)',
            r.range_start, r.range_end, ev.ratio, ev.event_number
            USING ERRCODE = 'check_violation';
        END IF;
        v_next := v_next || ROW(r.share_class_id, r.party_id, (r.range_start - 1) / ev.ratio + 1, r.range_end / ev.ratio)::public.share_register_range;
      END LOOP;
      v_state := v_next;
    END IF;
  END LOOP;
  RETURN QUERY SELECT s.share_class_id, s.party_id, s.range_start, s.range_end
                 FROM unnest(v_state) AS s
                ORDER BY s.range_start;
END;
$$;
