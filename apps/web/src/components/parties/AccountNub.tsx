// Port of Accounted's src/components/parties/AccountNub.tsx (parties.web.02), ported early by parties.web.01. Fortknox: next-intl is use-intl, fetch('/api/...') goes through apiFetch (the API path minus /api).

export function AccountNub({ account }: { account: string | null }) {
  if (!account) return <span className="text-muted-foreground">·</span>;
  return (
    <span className="rounded-sm bg-secondary px-1 py-px font-mono text-[12.5px] tabular-nums">
      {account}
    </span>
  );
}
