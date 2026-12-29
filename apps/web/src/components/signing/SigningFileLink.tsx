"use client";

import { useToast } from "@fortknox/ui/hooks/use-toast";
import type { ComponentProps } from "react";
import { useLocale, useTranslations } from "use-intl";
import { apiUrl } from "@/lib/api-base-url";
import { openApiFile } from "@/lib/bookkeeping/api-file";
import { downloadFile } from "@/lib/browser/download-file";
import {
  type ErrorLocale,
  getErrorMessage,
} from "@/lib/errors/get-error-message";

/**
 * A link to a file behind a signer's door (the document, its signed copy). Fortknox only: Accounted linked its own
 * origin. The member door needs the bearer token, which a link cannot carry, and the download attribute counts for
 * nothing on another origin, so the click fetches the file: `save` names the file it is saved as, without it the file
 * opens in a new tab. A refusal is a toast.
 */
export function SigningFileLink({
  path,
  save,
  onClick,
  ...props
}: Omit<ComponentProps<"a">, "href" | "download"> & {
  /** The API path of the file (SignerClient.documentUrl, signedCopyUrl). */
  path: string;
  save?: string;
}) {
  const tCommon = useTranslations("common");
  const locale = useLocale() as ErrorLocale;
  const { toast } = useToast();
  const url = apiUrl(path);
  const refuse = (title: string) => toast({ title, variant: "destructive" });

  const saveFile = async (filename: string) => {
    const result = await downloadFile({
      url,
      filename,
      preferServerFilename: true,
      locale,
    });
    if (result.ok) return;
    refuse(
      result.reason === "server"
        ? result.message
        : tCommon(
            result.reason === "timeout"
              ? "download_timeout"
              : "download_network",
          ),
    );
  };

  const openFile = async () => {
    try {
      const result = await openApiFile(path, { newTab: true });
      if (!result.ok)
        refuse(
          getErrorMessage(result.body, { statusCode: result.status, locale }),
        );
    } catch {
      refuse(tCommon("download_network"));
    }
  };

  return (
    <a
      {...props}
      href={url}
      download={save}
      target={save === undefined ? "_blank" : undefined}
      rel="noopener noreferrer"
      onClick={(event) => {
        event.preventDefault();
        onClick?.(event);
        void (save === undefined ? openFile() : saveFile(save));
      }}
    />
  );
}
