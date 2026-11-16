"use client";

import type * as React from "react";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/settings/SettingsRows.tsx (tenancy.web.05), with the props of the exports the
 * settings panels of integrations_core.web.05 read (MailConnectionsPanel, WhatsAppLinkPanel). Rendering any of them
 * throws until tenancy ports the file; the panels are mounted only by tenancy's settings sections.
 */

interface SettingsGroupProps {
  label?: React.ReactNode;
  help?: React.ReactNode;
  children: React.ReactNode;
  className?: string;
}

export function SettingsGroup(_props: SettingsGroupProps): never {
  throw new PortStub("src/components/settings/SettingsRows.tsx:SettingsGroup");
}

interface SettingsRowProps {
  label: React.ReactNode;
  htmlFor?: string;
  help?: React.ReactNode;
  align?: "center" | "baseline";
  borderless?: boolean;
  children: React.ReactNode;
  className?: string;
}

export function SettingsRow(_props: SettingsRowProps): never {
  throw new PortStub("src/components/settings/SettingsRows.tsx:SettingsRow");
}

export function SettingsRowEnd(_props: {
  children: React.ReactNode;
  className?: string;
}): never {
  throw new PortStub("src/components/settings/SettingsRows.tsx:SettingsRowEnd");
}

export function SettingsRowNote(_props: {
  children: React.ReactNode;
  className?: string;
}): never {
  throw new PortStub(
    "src/components/settings/SettingsRows.tsx:SettingsRowNote",
  );
}

export function SettingsSelect(
  _props: React.SelectHTMLAttributes<HTMLSelectElement> & {
    wrapperClassName?: string;
  },
): never {
  throw new PortStub("src/components/settings/SettingsRows.tsx:SettingsSelect");
}
