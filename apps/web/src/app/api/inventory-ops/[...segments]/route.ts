import { NextResponse, type NextRequest } from "next/server";
import { apiProxy } from "@/app/api/_lib/proxy";

const route = new RegExp(
  "^(?:suppliers(?:/[0-9a-f-]{36}(?:/ledger)?)?|purchases(?:/[0-9a-f-]{36}(?:/(?:receive|payments|cancel|reverse))?)?|inventory/(?:batches(?:/[0-9a-f-]{36}/state)?|adjustments|counts|movements|opening(?:/template|/imports/(?:preview|commit))?|products/[0-9a-f-]{36}/(?:valuation|units|threshold))|catalog/products|invoices/[0-9a-f-]{36}/(?:returns(?:/[0-9a-f-]{36}/refund)?|return-lines/[0-9a-f-]{36}/disposition)|purchases/[0-9a-f-]{36}/(?:supplier-returns|credits)|suppliers/[0-9a-f-]{36}/credits/[0-9a-f-]{36}/(?:applications|refunds)|reports/(?:financial|reconciliation))$",
  "i",
);

/**
 * Inventory / purchasing write path. Multipart bodies (the opening-stock
 * spreadsheet upload) are forwarded as a raw buffer so the boundary survives;
 * the template download keeps its `content-disposition` filename.
 */
async function forward(request: NextRequest, { params }: RouteContext<"/api/inventory-ops/[...segments]">) {
  const path = (await params).segments.join("/");
  if (!route.test(path)) return NextResponse.json({ code: "not_found" }, { status: 404 });

  const headers: Record<string, string> = {};
  const key = request.headers.get("Idempotency-Key");
  if (key) headers["Idempotency-Key"] = key;

  const contentType = request.headers.get("content-type") ?? "";
  let body: BodyInit | undefined;
  if (request.method !== "GET" && request.method !== "HEAD") {
    if (contentType.includes("multipart/form-data")) {
      headers["Content-Type"] = contentType;
      body = await request.arrayBuffer();
    } else {
      headers["Content-Type"] = "application/json";
      body = await request.text();
    }
  }

  return apiProxy("/" + path + request.nextUrl.search, {
    method: request.method,
    headers,
    body,
  });
}

export { forward as GET, forward as POST, forward as PUT };
