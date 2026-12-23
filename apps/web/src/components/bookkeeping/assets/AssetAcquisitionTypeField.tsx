"use client";

// Port of Accounted's src/components/bookkeeping/assets/AssetAcquisitionTypeField.tsx (bookkeeping.web.10), ported early by bookkeeping.delta.07
// for the asset dialogs at the pin. Fortknox: @fortknox/ui, use-intl for next-intl, apiFetch (the API path minus /api).

import { Label } from "@fortknox/ui/components/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@fortknox/ui/components/select";
import { useTranslations } from "use-intl";
import { HelpPopover } from "@/components/ui/help-popover";
import { ASSET_ACQUISITION_TYPES } from "@/lib/bokslut/assets/acquisition-type";
import type { AssetAcquisitionType } from "@/types";

interface AssetAcquisitionTypeFieldProps {
  id: string;
  value: AssetAcquisitionType;
  onChange: (value: AssetAcquisitionType) => void;
  disabled?: boolean;
}

/**
 * How the asset came onto the books: the row it gets in the årsredovisning
 * note on anläggningstillgångar. Shared by the create and the edit dialog.
 */
export function AssetAcquisitionTypeField({
  id,
  value,
  onChange,
  disabled,
}: AssetAcquisitionTypeFieldProps) {
  const t = useTranslations("assets.acquisition");
  return (
    <div className="space-y-1.5">
      <div className="flex items-center gap-2">
        <Label htmlFor={id}>{t("label")}</Label>
        <HelpPopover>{t("help")}</HelpPopover>
      </div>
      <Select
        value={value}
        onValueChange={(next) => onChange(next as AssetAcquisitionType)}
        disabled={disabled}
      >
        <SelectTrigger id={id}>
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          {ASSET_ACQUISITION_TYPES.map((type) => (
            <SelectItem key={type} value={type}>
              {t(type)}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  );
}
