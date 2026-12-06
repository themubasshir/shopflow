import { NextResponse } from "next/server";
import { apiBase } from "@/lib/api-base";
import { readSessionToken } from "@/lib/session";

/** Response headers worth carrying back to the browser verbatim. */
const PASS_THROUGH = ["content-type", "content-disposition"];

/**
 * Authenticated proxy shared by the /api/* route handlers. Reads the JWT from
 * the httpOnly cookie, forwards the request to the API and streams the response
 * (including the {error,code,details} envelope) back so the browser can localize
 * it. The token never reaches client JS.
 *
 * Multipart bodies (file uploads) are forwarded as a raw buffer with their
 * original boundary so the API can parse them; everything else goes as JSON.
 * `content-disposition` is echoed back so file downloads keep their filename.
 */
export async function apiProxy(
  path: string,
  init: RequestInit = {},
): Promise<NextResponse> {
  const token = await readSessionToken();
  if (!token) {
    return NextResponse.json(
      { error: "Sign in required", code: "unauthenticated", details: {} },
      { status: 401 },
    );
  }

  const callerContentType = new Headers(init.headers).get("content-type") ?? "";
  const headers: Record<string, string> = {
    "Content-Type": callerContentType || "application/json",
    Authorization: `Bearer ${token}`,
    ...(init.headers as Record<string, string> | undefined),
  };

  const res = await fetch(`${apiBase()}${path}`, {
    ...init,
    headers,
    cache: "no-store",
  });
  const body = res.status === 204 ? null : await res.arrayBuffer();

  const out = new Headers({ "Cache-Control": "no-store" });
  for (const name of PASS_THROUGH) {
    const value = res.headers.get(name);
    if (value) out.set(name, value);
  }
  if (!out.has("content-type")) out.set("content-type", "application/json");

  return new NextResponse(body, { status: res.status, headers: out });
}
