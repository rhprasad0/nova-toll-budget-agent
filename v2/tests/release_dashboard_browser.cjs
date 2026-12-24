// Exercise the real static documents, route rewrite, and release-prefixed assets without JavaScript.
const assert = require("node:assert/strict");
const { createServer } = require("node:http");
const { mkdir, readFile } = require("node:fs/promises");
const path = require("node:path");
const vm = require("node:vm");
const { chromium } = require("playwright");

(async () => {
  const root = path.resolve(__dirname, "../agent");
  const output = path.resolve(__dirname, "../../test-results/release-dashboard");
  const routing = /** @type {{handler(event: {request: {method: string, uri: string}}): {uri: string}}} */ ({});
  vm.runInNewContext(await readFile(path.join(root, "public-report-routes.js"), "utf8"), routing);
  /** @type {string[]} */
  const missing = [];
  const server = createServer(async (request, response) => {
    const pathname = new URL(request.url || "/", "http://localhost").pathname;
    const uri = routing.handler({ request: { method: request.method || "GET", uri: pathname } }).uri;
    const name = uri === "/" ? "dev_chat.html" : uri.replace(/^\/releases\/local\//, "/").slice(1);
    const file = path.resolve(root, name);
    if (!file.startsWith(root + path.sep)) { response.writeHead(404).end(); return; }
    try {
      const source = await readFile(file);
      response.setHeader("content-type", file.endsWith(".css") ? "text/css" : file.endsWith(".png") ? "image/png" : "text/html");
      response.end(file.endsWith(".html")
        ? source.toString().replaceAll('"/assets/', '"/releases/local/assets/').replaceAll("${environment}", "development")
        : source);
    } catch {
      missing.push(uri);
      response.writeHead(404).end();
    }
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", () => resolve(undefined)));
  const address = /** @type {import("node:net").AddressInfo} */ (server.address());
  const origin = `http://127.0.0.1:${address.port}`;
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext({ javaScriptEnabled: false, viewport: { width: 1440, height: 1000 } });
    const page = await context.newPage();
    for (const source of ["/", "/faq.html", "/cost-dashboard"]) {
      await page.goto(origin + source);
      await page.setViewportSize({ width: 320, height: 740 });
      assert.equal(await page.locator(".nav-links").evaluate(node => node.scrollWidth <= node.clientWidth), true, `navigation overflows on ${source}`);
      const link = page.getByRole("navigation", { name: "Project pages" }).getByRole("link", { name: "Release", exact: true });
      await link.click();
      assert.equal(new URL(page.url()).pathname, "/release-dashboard");
      await page.getByRole("heading", { name: "A measured step forward." }).waitFor();
    }
    for (const source of ["/", "/faq.html", "/release-dashboard"]) {
      await page.setViewportSize({ width: 1440, height: 1000 });
      await page.goto(origin + source);
      await page.setViewportSize({ width: 320, height: 740 });
      assert.equal(await page.locator(".nav-links").evaluate(node => node.scrollWidth <= node.clientWidth), true, `navigation overflows on ${source}`);
      const nav = await page.locator(".nav-links").boundingBox();
      assert.ok(nav && nav.x >= 0 && nav.x + nav.width <= 320, `navigation leaves the viewport on ${source}`);
      await page.getByRole("navigation", { name: "Project pages" }).getByRole("link", { name: "Latency", exact: true }).click();
      assert.equal(new URL(page.url()).pathname, "/releases/local/assets/latency.html");
      await page.getByRole("heading", { level: 1, name: /Removing the guardrail/ }).waitFor();
      assert.equal(await page.locator(".nav-links").evaluate(node => node.scrollWidth <= node.clientWidth), true, "navigation overflows on the latency page");
      const body = await page.locator("body").boundingBox();
      assert.ok(body && body.width <= 320, "latency page overflows at 320px");
    }
    await page.getByRole("navigation", { name: "Project pages" }).getByRole("link", { name: "RAG", exact: true }).click();
    assert.equal(new URL(page.url()).pathname, "/releases/local/assets/rag.html");
    await page.getByRole("heading", { level: 1, name: /Answers from documents/ }).waitFor();
    assert.equal(await page.locator("html").evaluate(node => node.scrollWidth <= node.clientWidth), true, "RAG page overflows at 320px");
    assert.equal(await page.locator('nav a[aria-current="page"]').innerText(), "RAG");
    assert.equal(await page.locator("script").count(), 0);
    assert.equal(await page.locator(".steps li").count(), 6);
    assert.equal(await page.locator("#retrieved tbody tr").count(), 5);
    assert.equal(await page.getByRole("link", { name: "Try the document search demo" }).getAttribute("href"), "https://dev.tollchat.ai/#dock");
    assert.equal(await page.locator("#retrieved").evaluate(node => node.scrollWidth <= (node.parentElement?.clientWidth ?? 0)), true, "every column of the example fits at 320px");
    await page.getByRole("navigation", { name: "Project pages" }).getByRole("link", { name: "Latency", exact: true }).click();
    await page.setViewportSize({ width: 1440, height: 1000 });
    assert.equal(await page.locator('nav a[aria-current="page"]').innerText(), "Latency");
    assert.equal(await page.locator("script").count(), 0);
    assert.equal(await page.locator("#latency-results tbody tr").count(), 4);
    assert.match(await page.locator("#guardrail-time").innerText(), /Current price\s+5\s+0\.93\s+1\.13/);
    assert.match(await page.locator("#latency-results").innerText(), /Annual commute\s+Final answer\s+13\.31\s+18\.66\s+11\.89\s+15\.98\s+−1\.42 \(−2\.89 to 0\.93\)/);
    assert.match(await page.locator("main").innerText(), /every interval includes zero/);
    await page.goto(origin + "/release-dashboard");
    await page.setViewportSize({ width: 1440, height: 1000 });
    assert.equal(await page.locator('nav a[aria-current="page"]').innerText(), "Release");
    assert.equal(await page.locator("script").count(), 0);
    assert.match(await page.locator("#prompt-2-3-15 .score-grid").innerText(), /269\/300/);
    assert.match(await page.locator("#prompt-2-3-15 .verdict").innerText(), /includes zero/);
    assert.equal(await page.locator("#family-results tbody tr").count(), 8);
    assert.match(await page.locator("#prompt-2-3-15 .regression").innerText(), /23\/30.*76\.7%/s);
    assert.equal(await page.getByRole("img", { name: /Observed gain of 4.0/ }).count(), 1);
    assert.equal(await page.locator("#prompt-2-3-15").getByRole("meter").count(), 8);
    await page.locator("#methodology summary").focus();
    await page.keyboard.press("Enter");
    assert.equal(await page.locator("#methodology[open]").count(), 1);
    assert.match(await page.locator("#methodology").innerText(), /10,000 bootstrap draws/);
    await page.keyboard.press("Enter");
    await page.goto(origin + "/release-dashboard/");
    assert.equal((await page.getByRole("link", { name: "Prompt 2.3.15 / renderer 1.0.2 ↓", exact: true }).getAttribute("href")), "#prompt-2-3-15");
    assert.equal((await page.getByRole("link", { name: "v1.2.0 · Prompt 2.3.17 / tool 1.6.0 ↓", exact: true }).getAttribute("href")), "#prompt-2-3-17");
    assert.equal(await page.getByRole("heading", { level: 1 }).count(), 1);
    assert.match(await page.locator("#prompt-2-3-17 .score-grid").innerText(), /78\.4%.*324\/375/s);
    assert.equal(await page.locator("#holdout-comparison tbody tr").count(), 8);
    assert.match(await page.locator("#holdout-comparison").innerText(), /Not comparable/);
    await mkdir(output, { recursive: true });
    await page.screenshot({ path: path.join(output, "desktop.png"), fullPage: true });
    for (const width of [390, 320]) {
      await page.setViewportSize({ width, height: 844 });
      const size = await page.locator("body").boundingBox();
      assert.ok(size && size.width <= width, `body overflows at ${width}px`);
      for (const selector of ["#prompt-2-3-17 .score-grid", "#prompt-2-3-17 .contracts", "#prompt-2-3-17 .table-wrap", "#prompt-2-3-15 .score-grid", "#prompt-2-3-15 .verdict-panel", "#prompt-2-3-15 .contracts", ".nav-links"]) {
        const box = await page.locator(selector).boundingBox();
        assert.ok(box && box.x >= 0 && box.x + box.width <= width, `${selector} overflows at ${width}px`);
      }
      await page.screenshot({ path: path.join(output, `mobile-${width}.png`), fullPage: true });
    }
    assert.deepEqual(missing, []);
    console.log("Release dashboard: navigation, no-JavaScript rendering, keyboard disclosure, charts, and mobile layouts passed.");
  } finally {
    await browser.close();
    await new Promise(resolve => server.close(() => resolve(undefined)));
  }
})().catch(error => { console.error(error); process.exit(1); });
