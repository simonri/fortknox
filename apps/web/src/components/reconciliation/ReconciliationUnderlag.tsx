"use client";

import {
  HOVER_REVEAL_CLASS,
  QUIET_LINK_CLASS,
} from "@fortknox/ui/components/dry-table";
import { useToast } from "@fortknox/ui/hooks/use-toast";
import { Paperclip } from "lucide-react";
import {
  type MouseEvent,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import { useTranslations } from "use-intl";
import { apiUrl } from "@/lib/api-base-url";
import { openDeferredTab } from "@/lib/browser/deferred-tab";
import { shrinkImageForUpload } from "@/lib/documents/shrink-image";
import {
  exceedsHostedUploadLimit,
  isShrinkableImage,
  tooLargeMessage,
} from "@/lib/documents/upload-size";
import { getErrorMessage as getUserErrorMessage } from "@/lib/errors/get-error-message";
import { apiFetch } from "@/lib/extensions/api-fetch";
import type { ReconciliationAttachment } from "@/lib/reconciliation/schemas";
import { cn, formatDate } from "@/lib/utils";

/**
 * The underlag of one account's balansdag: the files it was reconciled
 * against (kontoutdrag, engagemangsbesked, reskontralista, inventering).
 * Lists what is attached for the date, attaches more, and lets a member
 * withdraw a wrong file (a stamp, the file stays). Reads and writes the
 * attachments routes under /api/reconciliation/accounts/{key}/attachments.
 *
 * Fortknox: the routes are /reconciliation/accounts/{key}/attachments on the API (apiFetch, the FormData upload
 * included). The file link pointed a new tab straight at the same-origin route; the API is another origin and takes
 * the bearer token, which a navigated tab cannot send, so the click opens the tab synchronously (openDeferredTab),
 * reads the bytes with apiFetch and points the tab at them as an object URL (the DocumentViewButton precedent). A
 * failed read shows the route's body in the tab, as the navigated tab did.
 */

interface ReconciliationUnderlagProps {
  accountKey: string;
  /** The balansdag the files document: the sign-off date in play. */
  throughDate: string;
  canWrite?: boolean;
}

const ACCEPT = "application/pdf,image/jpeg,image/png,image/webp";

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} kB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function ReconciliationUnderlag({
  accountKey,
  throughDate,
  canWrite = true,
}: ReconciliationUnderlagProps) {
  const t = useTranslations("reconciliation_underlag");
  const { toast } = useToast();
  const [attachments, setAttachments] = useState<
    ReconciliationAttachment[] | null
  >(null);
  const [busy, setBusy] = useState<string | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const base = `/reconciliation/accounts/${encodeURIComponent(accountKey)}/attachments`;

  const load = useCallback(async () => {
    try {
      const res = await apiFetch(`${base}?through_date=${throughDate}`);
      if (!res.ok) {
        setAttachments([]);
        return;
      }
      const json = await res.json();
      setAttachments(
        (json.data?.attachments ?? []) as ReconciliationAttachment[],
      );
    } catch {
      setAttachments([]);
    }
  }, [base, throughDate]);

  useEffect(() => {
    void load();
  }, [load]);

  async function upload(files: FileList | null) {
    if (!files || files.length === 0) return;
    setBusy("upload");
    try {
      for (const original of Array.from(files)) {
        // Hosted functions refuse bodies over 4.5 MB before the route runs
        // (no logs, no message); shrink images, refuse the rest with a reason.
        let file = original;
        if (
          exceedsHostedUploadLimit(file.size) &&
          isShrinkableImage(file.type)
        ) {
          file = await shrinkImageForUpload(file);
        }
        if (exceedsHostedUploadLimit(file.size)) {
          toast({
            title: t("too_large_title"),
            description: tooLargeMessage(file.size),
            variant: "destructive",
          });
          continue;
        }
        const form = new FormData();
        form.set("file", file);
        form.set("through_date", throughDate);
        const res = await apiFetch(base, { method: "POST", body: form });
        const json = await res.json().catch(() => ({}));
        if (!res.ok) {
          toast({
            title: t("upload_failed"),
            description: getUserErrorMessage(json, { statusCode: res.status }),
            variant: "destructive",
          });
          continue;
        }
        toast({ title: t("attached", { name: file.name }) });
      }
      await load();
    } finally {
      setBusy(null);
      if (inputRef.current) inputRef.current.value = "";
    }
  }

  async function remove(attachment: ReconciliationAttachment) {
    setBusy(attachment.id);
    try {
      const res = await apiFetch(`${base}/${attachment.id}`, {
        method: "DELETE",
      });
      const json = await res.json().catch(() => ({}));
      if (!res.ok) {
        toast({
          title: t("remove_failed"),
          description: getUserErrorMessage(json, { statusCode: res.status }),
          variant: "destructive",
        });
        return;
      }
      toast({ title: t("removed", { name: attachment.file_name }) });
      await load();
    } finally {
      setBusy(null);
    }
  }

  function openFile(e: MouseEvent<HTMLAnchorElement>, attachmentId: string) {
    e.preventDefault();
    const tab = openDeferredTab();
    if (tab.blocked) return;
    void (async () => {
      try {
        const res = await apiFetch(`${base}/${attachmentId}`);
        const url = URL.createObjectURL(await res.blob());
        if (!tab.navigate(url)) URL.revokeObjectURL(url);
        // The tab holds its own handle on the blob once it has loaded it; release ours after a while.
        else setTimeout(() => URL.revokeObjectURL(url), 60_000);
      } catch {
        // A network failure leaves nothing to show; no blank tab lingers.
        tab.close();
      }
    })();
  }

  return (
    <section aria-label={t("heading")} className="space-y-1.5">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <h3 className="text-[11px] font-medium uppercase tracking-[0.07em] text-muted-foreground">
          {t("heading_dated", { date: formatDate(throughDate) })}
        </h3>
        {attachments !== null && attachments.length === 0 && (
          <span
            className="text-[12.5px] text-muted-foreground"
            title={t("empty")}
          >
            {t("empty_short")}
          </span>
        )}
        {canWrite && (
          <>
            <input
              ref={inputRef}
              type="file"
              accept={ACCEPT}
              multiple
              className="hidden"
              onChange={(e) => void upload(e.target.files)}
              aria-label={t("attach")}
            />
            <button
              type="button"
              onClick={() => inputRef.current?.click()}
              disabled={busy !== null}
              aria-busy={busy === "upload"}
              className={cn(QUIET_LINK_CLASS, "inline-flex items-center gap-1")}
            >
              <Paperclip className="h-3 w-3" aria-hidden="true" />
              {t("attach")}
            </button>
          </>
        )}
      </div>
      {attachments === null || attachments.length === 0 ? null : (
        <ul className="max-w-[560px] divide-y divide-border/60 text-[13px]">
          {attachments.map((a) => (
            <li key={a.id} className="group flex items-center gap-3 py-1.5">
              <a
                href={apiUrl(`${base}/${a.id}`)}
                target="_blank"
                rel="noopener noreferrer"
                onClick={(e) => openFile(e, a.id)}
                className={cn(QUIET_LINK_CLASS, "min-w-0 flex-1 truncate")}
                data-ph-mask
              >
                {a.file_name}
              </a>
              <span className="shrink-0 text-[11px] tabular-nums text-muted-foreground">
                {formatSize(a.size_bytes)} · {formatDate(a.uploaded_at)}
              </span>
              {canWrite && (
                <button
                  type="button"
                  onClick={() => void remove(a)}
                  disabled={busy !== null}
                  className={cn(
                    QUIET_LINK_CLASS,
                    HOVER_REVEAL_CLASS,
                    "shrink-0",
                  )}
                >
                  {t("remove")}
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
