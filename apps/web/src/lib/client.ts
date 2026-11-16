import { createClient } from "@fortknox/client/client";
import { apiBaseUrl } from "@/lib/api-base-url";
import { toApiError } from "@/lib/api-error";
import { refreshAccessToken } from "@/lib/auth-token";

/** Sent with a write so the API can replay its first response to a retry
 *  instead of applying it twice (services/api idempotency.py). */
export const IDEMPOTENCY_HEADER = "Idempotency-Key";

export const client = createClient({
  baseUrl: apiBaseUrl(),
  credentials: "include",
});

client.interceptors.error.use(async (error, response) => {
  if (response?.status === 401) await refreshAccessToken();
  return toApiError(error, response);
});
