import type { Icon } from "@/components/icons";
import { markPortStub } from "@/lib/port-stub";
import type { NavGateFlags } from "./nav-v2";

/**
 * Stub of Accounted's src/components/dashboard/nav-v3.ts (reports.web.07), the shell's menu tree, which the command
 * palette's pages derive from (components/common/palette-pages.ts, web_shell.delta.01). The types are copied
 * verbatim; the tree is empty and the helpers answer for an empty tree (no rows, no place) until reports ports it,
 * so the palette offers its actions and no pages meanwhile.
 */
export type NavAreaId =
  | "todo"
  | "money"
  | "sales"
  | "purchases"
  | "documents"
  | "ledger"
  | "tax"
  | "reports"
  | "payroll"
  | "company"
  | "agents"
  | "settings"
  | "byra";

export interface NavV3Item extends NavGateFlags {
  labelKey: string;
  icon: Icon;
  /**
   * Route prefixes that have no row of their own and belong under this one
   * (/mileage under Utlägg, the income declarations under Bokslut).
   */
  match?: readonly string[];
}

export interface NavV3Group {
  /** A labelled group ("Register", "Styr"); absent for the area's plain rows. */
  labelKey?: string;
  items: NavV3Item[];
}

/** The area's create button: a link to the existing create route, or one of the shell's own dialogs. */
export interface NavV3Create extends NavGateFlags {
  labelKey: string;
  /** The button's symbol: a plus on create, the upload arrow on Ladda upp (port spec, symbols on buttons). */
  symbol?: "upload";
  /**
   * Done by the shell instead of following `href`: the byrå's "Nytt
   * klientbolag" confirm, or the inbox's file dialog.
   */
  action?: "new-client" | "upload-inbox";
}

/** A quiet link at the bottom of the area sidebar, labelled by its settings_nav key. */
export interface NavV3SettingsLink {
  href: string;
  /** The settings_nav message key of the section the link opens. */
  labelKey: string;
}

export interface NavV3Area {
  id: NavAreaId;
  labelKey: string;
  icon: Icon;
  /** Where on the rail: groups are divided by a small gap; 'foot' is pinned at the bottom. */
  rail: 0 | 1 | 2 | 3 | "foot";
  groups: NavV3Group[];
  /**
   * The area's create action as candidates: the first one whose gates pass is
   * the button (the inbox upload lands on the new Inkorg page inside its
   * rollout and on the Underlag workspace outside it). gateAreas leaves at
   * most one.
   */
  create?: NavV3Create[];
  settings?: NavV3SettingsLink[];
  /** Route prefixes that belong to the area without lighting a row (help and extensions under Inställningar, Koppla en agent under Agenter). */
  owns?: readonly string[];
}

export interface NavPlace {
  area: NavAreaId;
  /** The href of the row the URL belongs to; null when the area owns the route without a row. */
  href: string | null;
}

export const NAV_V3_AREAS: NavV3Area[] = [];

export function areaCreate(_area: NavV3Area): NavV3Create | undefined {
  markPortStub("src/components/dashboard/nav-v3.ts:areaCreate");
  return undefined;
}

export function areaCreatePage(_area: NavV3Area): NavV3Create | undefined {
  markPortStub("src/components/dashboard/nav-v3.ts:areaCreatePage");
  return undefined;
}

export function areaItems(_area: NavV3Area): NavV3Item[] {
  markPortStub("src/components/dashboard/nav-v3.ts:areaItems");
  return [];
}

export function gateAreas(
  _areas: NavV3Area[],
  _passes: (item: NavGateFlags) => boolean,
): NavV3Area[] {
  markPortStub("src/components/dashboard/nav-v3.ts:gateAreas");
  return [];
}

export function hrefPath(href: string): string {
  markPortStub("src/components/dashboard/nav-v3.ts:hrefPath");
  return href;
}

export function resolveNavPlace(
  _pathname: string,
  _search: URLSearchParams | string = "",
  _claimedHref: string | null = null,
  _areas: NavV3Area[] = NAV_V3_AREAS,
): NavPlace | null {
  markPortStub("src/components/dashboard/nav-v3.ts:resolveNavPlace");
  return null;
}
