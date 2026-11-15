/** Where the app reports errors that point at a bug. The web app has no error reporting service yet, and its
 *  callers already log to the console, so this is the one place to connect one. */
export function captureException(
  _error: unknown,
  _extra?: Record<string, unknown>,
) {}
