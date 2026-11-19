"use client";

import { forwardRef } from "react";
import { UNIT_MAX_LENGTH } from "@/lib/invoices/units";
import { markPortStub } from "@/lib/port-stub";
import { cn } from "@/lib/utils";

/**
 * Stub of Accounted's src/components/invoices/UnitPicker.tsx (invoicing.web.06), the unit control the article form
 * (ArticleForm, ported early by parties.web.01) renders. Until invoicing ports the menu, the field is a plain text
 * input holding the same free-text unit (at most UNIT_MAX_LENGTH characters, as the picker's "Annan enhet" took), so
 * an article keeps its unit and a new one can still be typed. The props type is copied. Row:
 * docs/port/manifest/stubs/parties.csv.
 */
export interface UnitPickerProps
  extends Omit<
    React.ButtonHTMLAttributes<HTMLButtonElement>,
    "value" | "onChange" | "type"
  > {
  /** The stored unit: free text, so it may be one we do not suggest. */
  value: string | null | undefined;
  onChange: (unit: string) => void;
  /** `cell` sits inside a table cell (beside Antal); `field` is a boxed form field. */
  variant?: "cell" | "field";
  invalid?: boolean;
  defaultOpen?: boolean;
}

const UnitPicker = forwardRef<HTMLButtonElement, UnitPickerProps>(
  function UnitPicker(
    {
      value,
      onChange,
      invalid,
      className,
      id,
      name,
      disabled,
      "aria-label": ariaLabel,
    },
    _ref,
  ) {
    markPortStub("src/components/invoices/UnitPicker.tsx:default");
    return (
      <input
        id={id}
        name={name}
        type="text"
        aria-label={ariaLabel}
        aria-invalid={invalid ? true : undefined}
        disabled={disabled}
        maxLength={UNIT_MAX_LENGTH}
        value={value ?? ""}
        onChange={(e) => onChange(e.target.value)}
        className={cn(
          "rounded-lg border outline-none",
          invalid && "border-destructive",
          className,
        )}
      />
    );
  },
);

export default UnitPicker;
