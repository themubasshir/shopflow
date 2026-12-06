import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { chromium } from "playwright";

// Phase 4C browser suite: opening stock, stock-count correction, medicine
// batches and the bulk opening-stock spreadsheet — in both locales at desktop
// and mobile widths, plus the guards the shop cares about most: a cashier is
// refused outright, and an unclean spreadsheet cannot be confirmed.
//
// Usage: node tests/opening-e2e.mjs <origin> <resultFile> <outputDir>

const [origin, resultFile, output] = process.argv.slice(2);
assert.match(origin ?? "", /^http:\/\/127\.0\.0\.1:\d+$/);
await mkdir(output, { recursive: true });
const browser = await chromium.launch();
const browserErrors = [];
const proof = [];
const button = (page, name) => page.getByRole("button", { name, exact: true });
// The opening/count switch inside the dialog is a real tablist.
const tab = (page, name) => page.getByRole("tab", { name, exact: true });

async function login(context, locale, t, user) {
  const page = await context.newPage();
  page.on("pageerror", (error) => browserErrors.push(error.message));
  await page.goto(origin + "/" + locale + "/login");
  await page.getByLabel(t.email, { exact: true }).fill(user + "@shopflow.dev");
  await page.getByLabel(t.password, { exact: true }).fill("ShopFlow#Dev123");
  await button(page, t.signIn).click();
  await page.waitForURL(origin + "/" + locale);
  return page;
}

async function response(page, postfix, method, action) {
  const result = page.waitForResponse(
    (r) => new URL(r.url()).pathname.endsWith(postfix) && r.request().method() === method,
  );
  await action();
  const received = await result;
  assert.ok(received.ok(), `${postfix} -> ${received.status()} ${await received.text()}`);
  return received.json();
}

async function overflow(page, width) {
  assert.deepEqual(
    await page.evaluate(() => [document.documentElement.scrollWidth, window.innerWidth]),
    [width, width],
    "page must not scroll horizontally",
  );
}

/** Create a product through the catalog proxy; the UI is what stocks it. */
async function createProduct(page, body) {
  const res = await page.request.post(origin + "/api/catalog-ops/catalog/products", {
    data: body,
    // The web app's /api/* guard rejects a write with no Origin (CSRF defence);
    // a real browser always sends one on POST.
    headers: { Origin: origin },
  });
  assert.equal(res.status(), 201, await res.text());
  return res.json();
}

/**
 * The shop's real identity, straight from the API. The shell is compared
 * against this rather than a hardcoded name, so the assertion stays true for
 * any deployment.
 */
async function apiShop() {
  // Resolved the same way the server does, so this check follows the harness's
  // throwaway API rather than the build-time default.
  const apiBase =
    process.env.SHOPFLOW_API_URL ??
    process.env.NEXT_PUBLIC_API_URL ??
    "http://localhost:8001/api/v1";
  const login = await fetch(apiBase + "/auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email: "manager@shopflow.dev", password: "ShopFlow#Dev123" }),
  });
  if (!login.ok) assert.fail("api login failed: " + (await login.text()));
  const { access_token } = await login.json();
  const res = await fetch(apiBase + "/shop", {
    headers: { Authorization: "Bearer " + access_token },
  });
  if (!res.ok) assert.fail("api /shop failed: " + (await res.text()));
  return res.json();
}

function productBody(categoryId, sku, extra = {}) {
  return {
    category_id: categoryId,
    sku,
    name_en: "Opening Test " + sku,
    name_bn: "ওপেনিং টেস্ট " + sku,
    unit: "piece",
    units: [
      { name: "piece", name_bn: "টি", conversion_factor: "1", selling_price: "20", is_base: true },
    ],
    ...extra,
  };
}

/**
 * Open the Manage Stock dialog for one SKU from the products list.
 *
 * Scoped to a *visible* list item: during a streamed navigation Next.js leaves
 * the pre-render in the DOM, so a bare text match can resolve to the stale copy.
 * Every row carries its SKU regardless of locale, so this works in EN and BN.
 */
async function openDialog(page, locale, products, sku) {
  await page.goto(origin + "/" + locale + "/products?q=" + sku);
  await page.waitForLoadState("networkidle");
  const row = page.locator("ul > li:visible").filter({ hasText: sku }).first();
  await row.waitFor({ timeout: 20000 });
  await row.getByRole("button", { name: products.manageStock, exact: true }).click();
  await page.getByRole("dialog").waitFor({ timeout: 10000 });
}

try {
  for (const locale of ["en", "bn"]) {
    const t = JSON.parse(await readFile("src/messages/" + locale + ".json", "utf-8"));
    const p = t.products;
    const ms = t.manageStock;
    const imp = p.openingImport;
    const sign = "opening";

    for (const width of [1280, 375]) {
      const options = {
        viewport: { width, height: width === 375 ? 850 : 1050 },
        isMobile: width === 375,
        hasTouch: width === 375,
        reducedMotion: "reduce",
      };
      const ctx = await browser.newContext(options);
      const page = await login(ctx, locale, t.login, "manager");

      // --- the sidebar shows the shop's real identity -----------------------
      const shop = await apiShop();
      assert.ok(shop.name_en && shop.name_en !== t.app.name, "shop identity is the shop's own");
      if (width >= 1024) {
        const sidebar = page.locator("aside").first();
        const shown = (await sidebar.locator("p").first().innerText()).trim();
        assert.equal(shown, locale === "bn" ? shop.name_bn : shop.name_en);
        // The demo badge is tied to the shop's own flag, not baked into the UI:
        // a real deployment shows only the version.
        const footer = (await sidebar.locator("p").last().innerText()).trim();
        assert.match(footer, /v\d+\.\d+\.\d+/, "footer shows the real version");
        assert.equal(
          footer.includes(t.app.demoBadge),
          shop.is_demo,
          "demo badge appears exactly when the shop is the demo seed",
        );
      }

      const categories = await (
        await page.request.get(origin + "/api/catalog-ops/catalog/categories")
      ).json();
      const grocery = categories.find((c) => !c.is_medicine);
      const medicine = categories.find((c) => c.is_medicine);
      assert.ok(grocery && medicine);

      // --- opening stock for a tracked grocery product ----------------------
      // SKUs use the P4C- namespace: `MED-%` is reserved by the MedEx test
      // purge, which deletes matching batches and would trip the append-only
      // ledger trigger against the movements this suite creates.
      const token = randomUUID().slice(0, 8);
      const sku = "P4C-OP-" + token;
      const product = await createProduct(page, productBody(grocery.id, sku));
      assert.equal(Number(product.stock_on_hand), 0);

      await openDialog(page, locale, p, sku);
      const opened = await response(page, "/inventory/opening", "POST", async () => {
        const dialog = page.getByRole("dialog");
        await dialog.locator('input[name="quantity"]').fill("24");
        await dialog.locator('input[name="unit_cost"]').fill("15");
        await dialog.locator('input[name="reason"]').fill("Opening stock at go-live " + token);
        await button(page, ms.postOpening).click();
      });
      assert.equal(Number(opened.quantity_on_hand), 24);
      assert.equal(opened.movement_type, "opening");
      assert.equal(opened.reference_id.length, 36);
      await overflow(page, width);
      await page.screenshot({
        path: join(output, `p4c-${locale}-${width}-opening.png`),
        animations: "disabled",
      });

      // --- count correction moves stock to the counted value ----------------
      await tab(page, ms.mode.count).click();
      const counted = await response(page, "/inventory/counts", "POST", async () => {
        const dialog = page.getByRole("dialog");
        await dialog.locator('input[name="counted_quantity"]').fill("21");
        await dialog.locator('input[name="reason"]').fill("Shelf count after damage " + token);
        await button(page, ms.saveCount).click();
      });
      assert.equal(Number(counted.quantity_on_hand), 21);
      assert.equal(Number(counted.ledger_quantity), 21, "projection and ledger agree");
      await button(page, ms.close).click();

      // --- a medicine's opening needs a batch -------------------------------
      const medSku = "P4C-MED-" + token;
      const batch = "B-" + token.toUpperCase();
      const med = await createProduct(
        page,
        productBody(medicine.id, medSku, {
          is_medicine: true,
          medicine: {
            brand_name: "OpenBrand " + token,
            generic_name: "Paracetamol",
            strength: "500 mg",
            manufacturer: "Open Pharma",
            dosage_form: "Tablet",
            pack_size: "10",
          },
        }),
      );
      await openDialog(page, locale, p, medSku);
      const medOpening = await response(page, "/inventory/opening", "POST", async () => {
        const dialog = page.getByRole("dialog");
        await dialog.locator('input[name="batch_number"]').fill(batch);
        await dialog.locator('input[name="expiry_date"]').fill("2028-06-30");
        await dialog.locator('input[name="quantity"]').fill("10");
        await dialog.locator('input[name="reason"]').fill("Opening batch " + token);
        await button(page, ms.postOpening).click();
      });
      assert.equal(Number(medOpening.quantity_on_hand), 10);
      assert.equal(medOpening.batches.length, 1);
      assert.equal(medOpening.batches[0].batch_number, batch);
      assert.equal(medOpening.batches[0].expiry_date, "2028-06-30");

      // The count tab must offer that batch — it was created after mount.
      await tab(page, ms.mode.count).click();
      const picker = page.getByRole("dialog").locator("select");
      await picker.waitFor({ timeout: 10000 });
      await picker
        .locator("option", { hasText: batch })
        .first()
        .waitFor({ state: "attached", timeout: 10000 });
      assert.match(
        await picker.evaluate((el) => el.selectedOptions[0]?.textContent ?? ""),
        new RegExp(batch),
        "the freshly created batch is preselected for the count",
      );
      const medCount = await response(page, "/inventory/counts", "POST", async () => {
        const dialog = page.getByRole("dialog");
        await dialog.locator('input[name="counted_quantity"]').fill("9");
        await dialog.locator('input[name="reason"]').fill("Batch count " + token);
        await button(page, ms.saveCount).click();
      });
      assert.equal(Number(medCount.quantity_on_hand), 9);
      await button(page, ms.close).click();

      // --- the catalog row carries the pharmacy identity from the API -------
      await page.goto(origin + "/" + locale + "/products?q=" + medSku);
      await page.waitForLoadState("networkidle");
      const medRow = page.locator("ul > li:visible").filter({ hasText: medSku }).first();
      await medRow.waitFor({ timeout: 15000 });
      const rowText = await medRow.innerText();
      for (const expected of ["Paracetamol", "500 mg", "Open Pharma", "OpenBrand " + token]) {
        assert.ok(rowText.includes(expected), `catalog row must show ${expected}: ${rowText}`);
      }

      // --- bulk opening import: preview, then commit ------------------------
      const bulkSkus = ["P4C-IMP-A-" + token, "P4C-IMP-B-" + token];
      for (const bulkSku of bulkSkus) {
        await createProduct(page, productBody(grocery.id, bulkSku));
      }
      const csv = [
        "sku,quantity,unit,batch_number,expiry_date,manufacture_date,unit_cost,note",
        ...bulkSkus.map((s, i) => `${s},${i + 5},piece,,,,12.50,import row ${i + 1}`),
      ].join("\n");

      await page.goto(origin + "/" + locale + "/products?tab=opening");
      await page.waitForLoadState("networkidle");
      const preview = await response(page, "/inventory/opening/imports/preview", "POST", () =>
        page
          .locator('input[type="file"]')
          .setInputFiles({ name: "opening.csv", mimeType: "text/csv", buffer: Buffer.from(csv) }),
      );
      assert.equal(preview.valid_count, 2, JSON.stringify(preview.rows));
      assert.equal(preview.can_commit, true);
      await page.getByRole("button", { name: imp.commit, exact: true }).waitFor({ timeout: 10000 });

      const report = await response(page, "/inventory/opening/imports/commit", "POST", () =>
        button(page, imp.commit).click(),
      );
      assert.equal(report.posted, 2);
      assert.equal(report.requested, 2);
      await page.getByText(imp.result, { exact: true }).waitFor({ timeout: 15000 });
      await overflow(page, width);
      await page.screenshot({
        path: join(output, `p4c-${locale}-${width}-import.png`),
        animations: "disabled",
      });

      // --- an unclean file cannot be confirmed ------------------------------
      // The two bulk SKUs now hold stock, so repeating them is a conflict.
      const badCsv = [
        "sku,quantity,unit,batch_number,expiry_date,manufacture_date,unit_cost,note",
        `NO-SUCH-SKU-${token},3,piece,,,,,unknown sku`,
        `${bulkSkus[0]},4,piece,,,,,already stocked`,
      ].join("\n");
      const bad = await response(page, "/inventory/opening/imports/preview", "POST", () =>
        page
          .locator('input[type="file"]')
          .setInputFiles({ name: "bad.csv", mimeType: "text/csv", buffer: Buffer.from(badCsv) }),
      );
      assert.equal(bad.can_commit, false);
      assert.equal(bad.invalid_count, 1);
      assert.equal(bad.conflict_count, 1);
      assert.ok(
        await button(page, imp.commit).isDisabled(),
        "confirm stays disabled while a row is unclean",
      );

      // --- a cashier is refused, and never sees the write UI ----------------
      const tillCtx = await browser.newContext(options);
      const till = await login(tillCtx, locale, t.login, "cashier1");
      const forbidden = await till.request.post(
        origin + "/api/inventory-ops/inventory/opening",
        {
          headers: {
            Origin: origin,
            "Idempotency-Key": "cashier-" + randomUUID(),
            "Content-Type": "application/json",
          },
          data: { product_id: product.id, quantity: "5", reason: "cashier attempt" },
        },
      );
      assert.equal(forbidden.status(), 403, await forbidden.text());
      await till.goto(origin + "/" + locale + "/products?q=" + sku);
      await till.waitForLoadState("networkidle");
      assert.equal(
        await till.getByRole("button", { name: p.manageStock, exact: true }).count(),
        0,
        "a cashier sees no Manage stock button",
      );

      proof.push({
        locale,
        width,
        sku,
        product: product.id,
        opening_reference: opened.reference_id,
        medicine: med.id,
        batch,
        bulkSkus,
        posted: report.posted,
      });
      console.log(
        `${sign} ${locale} ${width}px: opening, count, medicine batch, bulk import, guards — ok`,
      );
      await tillCtx.close();
      await ctx.close();
    }
  }
  assert.deepEqual(browserErrors, []);
  await writeFile(resultFile, JSON.stringify(proof, null, 2));
} finally {
  await browser.close();
}
