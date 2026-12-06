/**
 * Base URL of the ShopFlow API.
 *
 * `NEXT_PUBLIC_API_URL` is inlined into the bundle at build time, so a built
 * web app is permanently bound to whichever API was configured when it was
 * built. That is right for production, but the browser verification runners
 * boot an API on an ephemeral port and start the *same* build against it — with
 * a build-time constant they would silently talk to the API at the old address.
 *
 * `SHOPFLOW_API_URL` is deliberately **not** prefixed with `NEXT_PUBLIC_`, so
 * Next.js leaves it for the server to read on every request. Server code (route
 * handlers, server components) therefore resolves the API at runtime, which is
 * what lets the verification harness pin a throwaway API. Browser JavaScript
 * never sees either variable; all writes are proxied by the route handlers.
 */
export function apiBase(): string {
  return (
    process.env.SHOPFLOW_API_URL ??
    process.env.NEXT_PUBLIC_API_URL ??
    "http://localhost:8001/api/v1"
  );
}
