"use client";

// Port of Accounted's src/components/transactions/TransactionForm.tsx (banking.web.06, ported early by banking.web.02).

import { Button } from "@fortknox/ui/components/button";
import { Input } from "@fortknox/ui/components/input";
import { Label } from "@fortknox/ui/components/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@fortknox/ui/components/select";
import { Textarea } from "@fortknox/ui/components/textarea";
import { zodResolver } from "@hookform/resolvers/zod";
import { useEffect, useMemo } from "react";
import { Controller, useForm } from "react-hook-form";
import { useTranslations } from "use-intl";
import { z } from "zod";
import { todayIsoStockholm } from "@/lib/dates/iso";
import { isSaneDateString } from "@/lib/utils";
import {
  type CreateTransactionInput,
  CURRENCIES,
  type Currency,
} from "@/types";

interface TransactionFormProps {
  onSubmit: (data: CreateTransactionInput) => Promise<void>;
  isLoading: boolean;
  /** Set by a host that owns the primary (a drawer's fixed footer): the form takes this id and renders no submit row of its own; the host's button submits it through the `form` attribute. */
  formId?: string;
}

const currencies: readonly Currency[] = CURRENCIES;

export default function TransactionForm({
  onSubmit,
  isLoading,
  formId,
}: TransactionFormProps) {
  const t = useTranslations("tx_form");
  const schema = useMemo(
    () =>
      z.object({
        date: z
          .string()
          .min(1, t("date_required"))
          // Single source of truth for the date rule, shared with the server
          // CreateTransactionSchema: rejects the 6-digit-year corruption a
          // native date input can emit ('202403-02-05') plus impossible /
          // out-of-range dates.
          .refine((s) => !s || isSaneDateString(s), t("date_invalid")),
        description: z.string().min(1, t("description_required")),
        amount: z.number().refine((n) => n !== 0, t("amount_required")),
        currency: z.enum(CURRENCIES),
        notes: z.string().optional(),
      }),
    [t],
  );
  type FormData = z.infer<typeof schema>;
  const {
    register,
    handleSubmit,
    control,
    setValue,
    formState: { errors },
  } = useForm<FormData>({
    resolver: zodResolver(schema),
    defaultValues: {
      date: "",
      description: "",
      amount: 0,
      currency: "SEK",
      notes: "",
    },
  });

  // Set date default on client only to avoid hydration mismatch
  useEffect(() => {
    setValue("date", todayIsoStockholm());
  }, []);

  const onFormSubmit = (data: FormData) => {
    onSubmit({
      date: data.date,
      description: data.description,
      amount: data.amount,
      currency: data.currency,
      notes: data.notes,
    });
  };

  return (
    <form
      id={formId}
      onSubmit={handleSubmit(onFormSubmit)}
      className="space-y-4"
    >
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
        <div className="space-y-2">
          <Label htmlFor="date">{t("date_label")}</Label>
          <Input
            id="date"
            type="date"
            min="1900-01-01"
            max="2100-12-31"
            {...register("date")}
          />
          {errors.date && (
            <p className="text-sm text-destructive">{errors.date.message}</p>
          )}
        </div>
        <div className="space-y-2">
          <Label htmlFor="currency">{t("currency_label")}</Label>
          <Controller
            name="currency"
            control={control}
            render={({ field }) => (
              <Select value={field.value} onValueChange={field.onChange}>
                <SelectTrigger>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {currencies.map((currency) => (
                    <SelectItem key={currency} value={currency}>
                      {currency}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            )}
          />
        </div>
      </div>

      <div className="space-y-2">
        <Label htmlFor="description">{t("description_label")}</Label>
        <Input
          id="description"
          placeholder={t("description_placeholder")}
          {...register("description")}
        />
        {errors.description && (
          <p className="text-sm text-destructive">
            {errors.description.message}
          </p>
        )}
      </div>

      <div className="space-y-2">
        <Label htmlFor="amount">{t("amount_label")}</Label>
        <Input
          id="amount"
          type="number"
          step="0.01"
          placeholder={t("amount_placeholder")}
          {...register("amount", { valueAsNumber: true })}
        />
        {errors.amount && (
          <p className="text-sm text-destructive">{errors.amount.message}</p>
        )}
        <p className="text-xs text-muted-foreground">{t("amount_help")}</p>
      </div>

      <div className="space-y-2">
        <Label htmlFor="notes" optional>
          {t("notes_label")}
        </Label>
        <Textarea
          id="notes"
          placeholder={t("notes_placeholder")}
          {...register("notes")}
        />
      </div>

      {!formId && (
        <Button type="submit" className="w-full" loading={isLoading}>
          {isLoading ? t("saving") : t("save")}
        </Button>
      )}
    </form>
  );
}
