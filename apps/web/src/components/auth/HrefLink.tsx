import { useRouter } from "@tanstack/react-router";
import { type AnchorHTMLAttributes, forwardRef } from "react";

/**
 * next/link for the auth pages' built hrefs (`/login?next=...`, a landing path from the API): an anchor that
 * navigates inside the app on a plain click, as Next's Link did. TanStack's Link wants a route id and a search
 * object, which these computed hrefs do not come as.
 */
export const Link = forwardRef<
  HTMLAnchorElement,
  AnchorHTMLAttributes<HTMLAnchorElement> & { href: string }
>(function Link({ href, onClick, ...rest }, ref) {
  const router = useRouter();
  return (
    <a
      ref={ref}
      href={href}
      {...rest}
      onClick={(event) => {
        onClick?.(event);
        if (
          event.defaultPrevented ||
          event.button !== 0 ||
          event.metaKey ||
          event.ctrlKey ||
          event.shiftKey ||
          event.altKey ||
          rest.target
        ) {
          return;
        }
        event.preventDefault();
        router.history.push(href);
      }}
    />
  );
});
