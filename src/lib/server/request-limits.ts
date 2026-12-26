/** Largest request body the browser gateway forwards: the 50 MiB file limit plus multipart overhead. */
export const MAX_GATEWAY_BODY_BYTES = 52 * 1024 * 1024;

/** True when the request declares a body larger than the gateway forwards. */
export function declaresOversizedBody(request: Request): boolean {
  const declared = request.headers.get("Content-Length");
  if (declared === null) return false;
  const length = Number(declared);
  return !Number.isFinite(length) || length > MAX_GATEWAY_BODY_BYTES;
}

/** A browser-gateway write must declare its length: Next.js would silently cut an undeclared stream. */
export function missingBodyLength(request: Request, pathname: string): boolean {
  return request.method === "POST" && pathname.startsWith("/api/backend/") && request.headers.get("Content-Length") === null;
}
