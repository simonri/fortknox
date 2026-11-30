CREATE FUNCTION public.invoices_freeze_ore_rounding() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
begin
  -- A draft follows the company setting until it is issued.
  if coalesce(new.status, 'draft') = 'draft' then
    return new;
  end if;
  -- Issued: the choice it was issued with stands.
  if tg_op = 'UPDATE' and coalesce(old.status, 'draft') <> 'draft' and old.ore_rounding is not null then
    new.ore_rounding := old.ore_rounding;
    return new;
  end if;
  -- Issued now, or inserted already issued, without a choice: the company's.
  if new.ore_rounding is null then
    new.ore_rounding := coalesce(
      (select cs.ore_rounding from public.company_settings cs where cs.company_id = new.company_id),
      true
    );
  end if;
  return new;
end;
$$;
