// Credential-free user journeys through the real frontend; run with Playwright on NODE_PATH.
const assert = require('node:assert/strict');
const { createServer } = require('node:http');
const { readFile, mkdir } = require('node:fs/promises');
const path = require('node:path');
const vm = require('node:vm');
const { chromium } = require('playwright');

(async () => {
  const root = path.resolve(__dirname, '../agent');
  const output = path.resolve(__dirname, '../../test-results/frontend-e2e');
  const routing = /** @type {{handler(event: {request: {method: string, uri: string}}): {uri: string}}} */ ({});
  vm.runInNewContext(await readFile(path.join(root, 'public-report-routes.js'), 'utf8'), routing);
  /** @type {import('node:http').ServerResponse | undefined} */
  let stream;
  /** @type {string[]} */
  const messages = [];
  let failChat = false;
  let resets = 0;
  const fixtureText = await readFile(path.resolve(__dirname, 'fixtures/markets/markets.json'), 'utf8');
  /** @type {import('../agent/assets/markets-contract.mjs').Snapshot} */
  const fixture = JSON.parse(fixtureText);
  const generatedAt = Date.parse(fixture.generated_at);
  const markets = { body: fixtureText, status: 200, requests: 0, hold: /** @type {Promise<void> | null} */ (null) };
  const server = createServer(async (request, response) => {
    const pathname = new URL(request.url || '/', 'http://localhost').pathname;
    if (pathname === '/api/reset') { resets += 1; response.setHeader('content-type', 'application/json'); response.end('{}'); return; }
    if (pathname === '/api/chat') {
      let body = ''; for await (const chunk of request) body += chunk;
      messages.push(JSON.parse(body).message);
      if (failChat) { response.writeHead(503, { 'content-type': 'application/json' }).end('{}'); return; }
      stream = response;
      response.writeHead(200, { 'content-type': 'application/x-ndjson' });
      response.write('\n'); return;
    }
    if (pathname === '/costs.json') { response.writeHead(503).end(); return; }
    if (pathname === '/releases/live/markets.json') {
      markets.requests += 1;
      if (markets.hold) await markets.hold;
      response.writeHead(markets.status, { 'content-type': 'application/json' }).end(markets.status === 200 ? markets.body : '{}');
      return;
    }
    const uri = routing.handler({ request: { method: request.method || 'GET', uri: pathname } }).uri;
    const file = path.resolve(root, uri === '/' ? 'dev_chat.html' : uri === '/chat.mjs' ? 'public_chat.mjs' : uri.slice(1));
    if (!file.startsWith(root + path.sep)) { response.writeHead(404).end(); return; }
    try {
      response.setHeader('content-type', file.endsWith('.mjs') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : file.endsWith('.png') ? 'image/png' : 'text/html');
      // The separate map browser test covers the actual renderer, pins and failures.
      const body = file.endsWith('/commute-map.mjs') ? 'export function mountCommuteMap() { document.querySelector("#map-loading").hidden = true; }'
        : file.endsWith('.html') ? (await readFile(file, 'utf8')).replaceAll('${environment}', 'development') : await readFile(file);
      response.end(body);
    } catch { response.writeHead(404).end(); }
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', () => resolve(undefined)));
  const origin = `http://127.0.0.1:${/** @type {import('node:net').AddressInfo} */ (server.address()).port}`;
  const browser = await chromium.launch();
  /** @param {import('playwright').Page} page */
  const ready = page => page.locator('#chat[aria-busy="false"] #message:not([disabled])').waitFor();
  /** @param {import('playwright').Page} page */
  const noOverflow = async page => assert.ok(await page.locator('html').evaluate(node => node.scrollWidth <= node.clientWidth), 'No horizontal page overflow');
  /** @param {import('../agent/public_chat.mjs').PublicEvent} event */
  const emit = event => { assert.ok(stream); stream.write(JSON.stringify(event) + '\n'); };
  /** @param {string} name @param {{width: number, height: number}} viewport @param {(page: import('playwright').Page) => Promise<void>} run */
  const flow = async (name, viewport, run) => {
    const context = await browser.newContext({ viewport });
    await context.tracing.start({ screenshots: true, snapshots: true });
    const page = await context.newPage();
    /** @type {string[]} */
    const errors = [];
    /** @type {string[]} */
    const external = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/*', route => {
      if (new URL(route.request().url()).origin !== origin) { external.push(route.request().url()); return route.abort(); }
      return route.continue();
    });
    try {
      await page.goto(origin); await ready(page);
      await run(page); assert.deepEqual(errors, []); assert.deepEqual(external, []);
      await context.tracing.stop(); console.log(`PASS: ${name}`);
    } catch (error) {
      await mkdir(output, { recursive: true });
      await page.screenshot({ path: path.join(output, `${name}.png`), fullPage: true });
      await context.tracing.stop({ path: path.join(output, `${name}.zip`) });
      throw error;
    } finally { await context.close(); }
  };

  /** @param {number} value */
  const dollars = value => `$${value.toFixed(2)}`;
  /** @param {number | null} value */
  const orDash = value => (value === null ? '–' : dollars(value));
  /** @type {() => void} */
  let releaseMarkets = () => {};
  /** @param {string} id */
  const symbolOf = id => { const found = fixture.symbols.find(symbol => symbol.id === id); assert.ok(found); return found; };
  /** @param {import('playwright').Page} page */
  const tableRows = page => page.locator('#candle-rows tr').evaluateAll(rows => rows.map(row => [...row.children].map(cell => cell.textContent || '')));
  /** @param {import('playwright').Page} page @param {import('../agent/assets/markets-contract.mjs').MarketSymbol} symbol @param {'m30' | 'h1' | 'd1'} length */
  const assertTableMatchesCandles = async (page, symbol, length) => {
    const rows = await tableRows(page);
    const expected = symbol.candles[length].slice(-12).reverse();
    assert.equal(rows.length, 12);
    rows.forEach((cells, index) => {
      const candle = expected[index];
      assert.deepEqual(cells.slice(1), [candle.open, candle.high, candle.low, candle.close, candle.average, candle.usual].map(orDash), `table row ${index} for ${symbol.id} ${length}`);
      assert.ok(cells[0].length > 4, 'The first column names the candle start');
    });
    const readout = await page.locator('#readout').innerText();
    assert.ok(readout.includes(dollars(symbol.candles[length].at(-1)?.close ?? NaN)), 'The chart readout shows the last candle');
  };
  /** @param {import('playwright').Page} page @param {import('../agent/assets/markets-contract.mjs').MarketSymbol} symbol */
  const assertChartHeading = async (page, symbol) => assert.equal(await page.locator('#chart-title').innerText(), `${symbol.code} · ${symbol.name}`);
  /** @param {import('playwright').Page} page */
  const chartRendered = page => page.locator('#chart canvas').first().waitFor();
  /** @param {import('playwright').Page} page */
  const feedState = page => page.locator('#feed-state');
  /** @param {string} name @param {{width: number, height: number}} viewport @param {(page: import('playwright').Page) => Promise<void>} run @param {{ at?: number, setup?: () => void }} [options] */
  const marketsFlow = async (name, viewport, run, { at = generatedAt + 60000, setup = () => {} } = {}) => {
    Object.assign(markets, { body: fixtureText, status: 200, requests: 0, hold: null }); setup();
    const context = await browser.newContext({ viewport });
    await context.tracing.start({ screenshots: true, snapshots: true });
    const page = await context.newPage();
    /** @type {string[]} */
    const errors = [];
    /** @type {string[]} */
    const external = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.clock.install({ time: at });
    await page.route('**/*', route => {
      if (new URL(route.request().url()).origin !== origin) { external.push(route.request().url()); return route.abort(); }
      return route.continue();
    });
    try {
      await page.goto(`${origin}/markets.html`);
      await run(page); assert.deepEqual(errors, []); assert.deepEqual(external, []);
      await context.tracing.stop(); console.log(`PASS: ${name}`);
    } catch (error) {
      await mkdir(output, { recursive: true });
      await page.screenshot({ path: path.join(output, `${name}.png`), fullPage: true });
      await context.tracing.stop({ path: path.join(output, `${name}.zip`) });
      throw error;
    } finally { await context.close(); }
  };
  try {
    await flow('desktop-starter-stream-reset', { width: 1440, height: 900 }, async page => {
      for (const font of ['system-ui', '"DejaVu Sans", sans-serif']) {
        const style = await page.addStyleTag({ content: `body { font-family: ${font}; }` });
        for (const selector of ['h1', '.project-evidence', '#chat', '.map-panel']) {
          const box = await page.locator(selector).boundingBox(); assert.ok(box);
          assert.ok(box.y >= 0 && box.y + box.height <= 901, `${selector} fits the first desktop screen with ${font}`);
        }
      await style.evaluate(node => node.parentNode?.removeChild(node));
      }
      await noOverflow(page);
      const sent = page.waitForResponse(response => response.url().endsWith('/api/chat'));
      await page.locator('[data-prompt-index="1"]').click(); await sent;
      assert.equal(messages.at(-1), 'How much take-home pay would I have after commuting from Leesburg to Washington on Mondays and Fridays, leaving at 8:30 AM and returning at 5:30 PM for 96 days a year, on a $130,000 gross annual salary?');
      assert.equal(await page.locator('#chat button[type="submit"]').isDisabled(), true);
      assert.equal(await page.locator('#reset').isDisabled(), true);
      emit({ type: 'tool', index: 0, label: 'Checking supported pricing', status: 'running' });
      await page.locator('.activities [data-status="running"]').waitFor();
      emit({ type: 'text', text: 'Reviewing the commute evidence.' });
      await page.getByText('Reviewing the commute evidence.', { exact: true }).waitFor();
      emit({ type: 'tool', index: 0, label: 'Checked supported pricing', status: 'completed' });
      emit({ type: 'answer', text: '**Historical estimate:** $2,400 per year.', blocked: false });
      assert.ok(stream); stream.end(); await ready(page);
      assert.equal(await page.locator('.answer strong').innerText(), 'Historical estimate:');
      assert.equal(await page.locator('.activities [data-status="completed"]').count(), 1);
      const resetsBeforeReload = resets;
      await page.reload(); await ready(page);
      assert.equal(await page.locator('.answer strong').innerText(), 'Historical estimate:', 'Refresh restores the finished chat');
      assert.equal(await page.locator('.activities [data-status="completed"]').count(), 1);
      assert.equal(await page.locator('#starter-wrap').isVisible(), false);
      assert.equal(resets, resetsBeforeReload, 'Refresh keeps the server session');
      await page.locator('#reset').click(); await ready(page);
      assert.equal(await page.locator('#transcript').innerText(), '');
      assert.equal(await page.locator('#starter-wrap').isVisible(), true);
      await page.reload(); await ready(page);
      assert.equal(await page.locator('#transcript').innerText(), '');
      assert.equal(resets, resetsBeforeReload + 2, 'New chat and a fresh load both reset');
      await page.evaluate(() => sessionStorage.setItem('tollchat-transcript', JSON.stringify({ started: Date.now() - 60 * 60 * 1000, html: '<p class="user-turn">Old question</p>' })));
      await page.reload(); await ready(page);
      assert.equal(await page.locator('#transcript').innerText(), '', 'A copy older than the session cookie is not restored');
      assert.equal(resets, resetsBeforeReload + 3);
      assert.equal(await page.evaluate(() => sessionStorage.getItem('tollchat-transcript')), null);
    });
    await flow('shared-theme-and-navigation', { width: 1440, height: 900 }, async page => {
      const palette = () => page.locator('html').evaluate(node => {
        const style = /** @type {Window} */ (node.ownerDocument.defaultView).getComputedStyle(node);
        return ['--ink', '--blue', '--paper'].map(name => style.getPropertyValue(name).trim());
      });
      const expected = await palette(); assert.deepEqual(expected, ['#20332f', '#087f83', '#f7f8f4']);
      for (const href of ['/cost-dashboard', '/release-dashboard', '/', '/faq.html', '/']) {
        await page.locator(`${href === '/faq.html' ? '.footer-links' : '.nav-links'} a[href="${href}"]`).click();
        await page.waitForURL(origin + href);
        assert.deepEqual(await palette(), expected);
        assert.deepEqual(await page.locator('.nav-links a').allTextContents(), href === '/cost-dashboard' ? ['Chat', 'Cost', 'Release'] : ['Chat', 'Cost', 'Release', 'Latency', 'RAG']);
        if (href === '/cost-dashboard') { await page.getByText('No valid billing snapshot', { exact: true }).waitFor(); assert.equal(await page.locator('#total').innerText(), 'Unavailable'); }
        if (href === '/faq.html') { assert.equal(await page.locator('.faq-list section').count(), 10); await page.locator('.contents a[href="#map-title"]').click(); await page.waitForURL(origin + '/faq.html#map-title'); }
        if (href === '/') await ready(page);
        await noOverflow(page);
      }
    });
    await flow('mobile-keyboard-long-answer-and-failure', { width: 390, height: 844 }, async page => {
      const count = messages.length;
      await page.locator('#message').fill('Estimate my commute.');
      await page.locator('#message').press('Shift+Enter');
      assert.equal(await page.locator('#message').inputValue(), 'Estimate my commute.\n');
      assert.equal(messages.length, count);
      const sent = page.waitForResponse(response => response.url().endsWith('/api/chat'));
      await page.locator('#message').press('Enter'); await sent;
      await page.locator('#chat[aria-busy="true"]').waitFor();
      const answer = '## Your historical estimate\n\n' + 'A longer explanation of route evidence, assumptions, and annual commute costs.\n\n'.repeat(18) + '`' + 'long-route-evidence-'.repeat(40) + '`';
      emit({ type: 'answer', text: answer, blocked: false }); assert.ok(stream); stream.end(); await ready(page);
      assert.equal(messages.at(-1), 'Estimate my commute.');
      assert.equal(await page.locator('.answer h2').innerText(), 'Your historical estimate');
      assert.equal(await page.locator('.answer p').count(), 19); await noOverflow(page);
      failChat = true; await page.locator('#message').fill('Try another route.');
      await page.locator('#message').press('Enter');
      await page.locator('.answer.error').waitFor(); await ready(page);
      assert.equal(await page.locator('.answer.error').innerText(), 'TollChat is temporarily unavailable. Please try again.');
      assert.equal(await page.locator('#reset').isEnabled(), true); await noOverflow(page);
    });
    failChat = false;
    await marketsFlow('markets-document-search-demo', { width: 1440, height: 900 }, async page => {
      await ready(page);
      const sent = page.waitForResponse(response => response.url().endsWith('/api/chat'));
      await page.getByRole('button', { name: 'Do I need an E-ZPass Flex to ride free on the 95 Express Lanes?' }).click(); await sent;
      assert.equal(messages.at(-1), 'Do I need an E-ZPass Flex to ride free on the 95 Express Lanes?');
      emit({ type: 'tool', index: 0, label: 'Searching toll documents', status: 'completed' });
      emit({ type: 'answer', text: 'Yes. [Express Lanes FAQs](https://www.expresslanes.com/faqs)', blocked: false });
      assert.ok(stream); stream.end(); await ready(page);
      assert.match(await page.locator('.activities').innerText(), /Searching toll documents/);
      assert.equal(await page.locator('.answer a').getAttribute('href'), 'https://www.expresslanes.com/faqs');
      await page.locator('#reset').click(); await ready(page);
      await page.getByRole('link', { name: 'See how the RAG works' }).click();
      await page.waitForURL(origin + '/assets/rag.html');
      await page.goto(origin); await ready(page);
      assert.equal(await page.getByText('Document search (RAG)').count(), 0, 'The production homepage has no demo until its agent has the tool');
    });
    await marketsFlow('markets-demo-link-lands-on-the-chat', { width: 390, height: 844 }, async page => {
      markets.hold = new Promise(resolve => { releaseMarkets = () => resolve(); });
      await page.goto(`${origin}/markets.html?demo#dock`);
      await page.addStyleTag({ content: '* { overflow-anchor: none !important; }' });
      releaseMarkets(); await chartRendered(page);
      const chip = await page.locator('[data-prompt-index="2"]').boundingBox(); assert.ok(chip);
      assert.ok(chip.y >= 0 && chip.y + chip.height <= 844, `The demo chip is on the first screen after prices load, got ${chip.y}`);
    });
    await mkdir(output, { recursive: true });
    for (const [width, height] of [[1440, 900], [390, 844]]) {
      const size = `${width}x${height}`;
      const viewport = { width, height };
      await marketsFlow(`markets-${size}-fixture-panels`, viewport, async page => {
        await page.locator('#tape .tile').first().waitFor(); await chartRendered(page);
        assert.equal(await page.locator('#tape .tile').count(), 4);
        assert.equal(await page.locator('#banner strong').innerText(), 'Simulated prices');
        assert.equal(await feedState(page).isVisible(), false, 'A fresh snapshot shows no delay notice');
        assert.equal(await page.locator('#market-body').isVisible(), true);
        assert.deepEqual(await page.locator('#intervals button').allTextContents(), ['30 min', '1 hour', '1 day']);
        const northbound = symbolOf('i95-nb');
        for (const symbol of fixture.symbols) {
          const tile = page.locator(`[data-focus-key="tile:${symbol.id}"]`);
          assert.ok((await tile.getAttribute('aria-label'))?.startsWith(symbol.name));
          assert.equal(await tile.locator('.tile-code').innerText(), symbol.code);
          assert.equal(await tile.getAttribute('data-open'), String(symbol.priced_now));
          if (symbol.last) assert.ok((await tile.locator('.tile-last').innerText()).includes(dollars(symbol.last.value)));
          if (symbol.priced_now) assert.ok((await tile.locator('.tile-delta').innerText()).includes('% vs usual'));
        }
        assert.equal(await page.locator('[data-focus-key="tile:i95-nb"] .tile-state').innerText(), 'Live');
        assert.equal(await page.locator('[data-focus-key="tile:i95-nb"]').getAttribute('aria-pressed'), 'true');
        await assertChartHeading(page, northbound);
        await assertTableMatchesCandles(page, northbound, 'm30');
        const firstCell = (await tableRows(page))[0][0];
        assert.ok(/Dec 15/.test(firstCell) && /6:30/.test(firstCell), `The newest candle starts at 6:30 AM Eastern on Dec 15, got ${firstCell}`);
        const movers = await page.locator('#mover-rows tr').evaluateAll(rows => rows.map(row => [...row.children].map(cell => cell.textContent || '')));
        assert.equal(movers.length, fixture.movers.length);
        fixture.movers.forEach((mover, index) => {
          assert.ok(movers[index][0].includes(mover.from) && movers[index][0].includes(mover.to));
          assert.equal(movers[index][1], dollars(mover.price));
          assert.equal(movers[index][2], orDash(mover.usual));
        });
        assert.equal(await page.locator('#heatmap tbody tr').count(), 7);
        const heat = northbound.heatmap[1][8];
        assert.ok(heat !== null);
        assert.equal(await page.locator('#heatmap tbody tr').nth(1).locator('td').nth(8).locator('.sr-only').innerText(), `Tue 8 AM: ${dollars(heat)} for the longest trip`);
        const stretches = await page.locator('#strip li .strip-price').allInnerTexts();
        assert.deepEqual(stretches.slice(0, northbound.stretches.length), northbound.stretches.map(stretch => dollars(stretch.price)));
        assert.deepEqual(await page.locator('#strip li .strip-name').allInnerTexts(), [...northbound.stretches.map(stretch => stretch.from), northbound.stretches.at(-1)?.to]);
        const facts = await page.locator('#pipeline div').evaluateAll(rows => rows.map(row => [row.querySelector('dt')?.textContent, row.querySelector('dd')?.textContent]));
        assert.deepEqual(facts.map(fact => fact[0]), ['Source', 'Last poll', 'Polls today', 'Load delay', 'History']);
        assert.equal(facts[2][1], `${fixture.pipeline.polls_received_today} of ${fixture.pipeline.polls_expected_today} expected`);
        assert.equal(facts[3][1], `${fixture.pipeline.ingest_delay_seconds} s`);
        assert.equal(facts[4][1], `${fixture.pipeline.history_days} days`);
        assert.equal(await page.locator('#chart-subtitle').innerText(), 'Dollars for the longest trip · Priced whenever its direction is open');
        await noOverflow(page);
        await page.screenshot({ path: path.join(output, `markets-${size}.png`), fullPage: true });
      });

      await marketsFlow(`markets-${size}-symbol-and-candle-length`, viewport, async page => {
        await page.locator('#tape .tile').first().waitFor(); await chartRendered(page);
        const eastbound = symbolOf('i66-eb');
        await page.locator('[data-focus-key="tile:i66-eb"]').click();
        assert.equal(await page.locator('[data-focus-key="tile:i66-eb"]').getAttribute('aria-pressed'), 'true');
        assert.equal(await page.locator('[data-focus-key="tile:i95-nb"]').getAttribute('aria-pressed'), 'false');
        await assertChartHeading(page, eastbound); await assertTableMatchesCandles(page, eastbound, 'm30');
        assert.ok((await page.locator('#chart-subtitle').innerText()).includes('Tolled weekdays 5:30 AM to 9:30 AM'));
        assert.ok((await page.locator('#heat-subtitle').innerText()).startsWith('I66·EB'));
        for (const [label, length] of /** @type {[string, 'h1' | 'd1' | 'm30'][]} */ ([['1 hour', 'h1'], ['1 day', 'd1'], ['30 min', 'm30']])) {
          await page.getByRole('button', { name: label, exact: true }).click();
          assert.deepEqual(await page.locator('#intervals [aria-pressed="true"]').allTextContents(), [label]);
          await assertTableMatchesCandles(page, eastbound, length);
          await assertChartHeading(page, eastbound);
          if (length === 'd1') assert.ok(!/\d:\d\d/.test((await tableRows(page))[0][0]), 'Daily candles are labelled by date');
        }
        const westbound = symbolOf('i66-wb');
        assert.equal(westbound.priced_now, false);
        await page.locator('[data-focus-key="tile:i66-wb"]').click();
        await assertChartHeading(page, westbound); await assertTableMatchesCandles(page, westbound, 'm30');
        assert.equal(await page.locator('[data-focus-key="tile:i66-wb"] .tile-state').innerText(), 'Not tolled now');
        assert.equal(await page.locator('[data-focus-key="tile:i66-wb"] .tile-delta').innerText(), 'Weekdays 3:00 PM to 7:00 PM');
        assert.equal(await page.locator('[data-focus-key="tile:i66-wb"]').getAttribute('data-open'), 'false');
        assert.ok((await page.locator('#chart-subtitle').innerText()).includes('Not tolled now: showing history'));
        assert.equal(await page.locator('#strip li').count(), 0);
        assert.equal(await page.locator('#strip-subtitle').innerText(), 'I66·WB · Not tolled right now');
        const southbound = symbolOf('i95-sb');
        assert.equal(southbound.priced_now, false);
        await page.locator('[data-focus-key="tile:i95-sb"]').click();
        assert.equal(await page.locator('[data-focus-key="tile:i95-sb"] .tile-state').innerText(), 'Not priced now');
        assert.ok((await page.locator('#chart-subtitle').innerText()).includes('Not priced now: showing history'));
        await assertTableMatchesCandles(page, southbound, 'm30');
        await noOverflow(page);
      });

      await marketsFlow(`markets-${size}-loading`, viewport, async page => {
        assert.equal(await feedState(page).innerText(), 'Loading toll prices…');
        assert.equal(await page.locator('#market-body').isVisible(), false);
        assert.equal(await page.locator('#banner').isVisible(), false);
        await ready(page); assert.equal(await page.locator('#message').isEnabled(), true);
        releaseMarkets();
        await page.locator('#tape .tile').first().waitFor();
        assert.equal(await feedState(page).isVisible(), false);
        await noOverflow(page);
      }, { setup: () => { markets.hold = new Promise(resolve => { releaseMarkets = () => resolve(); }); } });

      await marketsFlow(`markets-${size}-real-prices`, viewport, async page => {
        await page.locator('#tape .tile').first().waitFor();
        const banner = await page.locator('#banner').innerText();
        assert.ok(/^As of .*Dec 15.*7:00.* ET$/.test(banner), `The banner gives the Eastern generation time, got ${banner}`);
        assert.equal(await page.getByText('Simulated prices').count(), 0);
        assert.equal(await page.locator('#banner').getAttribute('data-simulated'), 'false');
        assert.equal(await page.locator('#pipeline dd').first().innerText(), 'Express-lane toll feeds');
        await noOverflow(page);
      }, { setup: () => { markets.body = JSON.stringify({ ...fixture, simulated: false }); } });

      await marketsFlow(`markets-${size}-delayed`, viewport, async page => {
        await page.locator('#tape .tile').first().waitFor(); await chartRendered(page);
        const notice = await feedState(page).innerText();
        assert.ok(notice.includes('Feed delayed') && notice.includes('42 minutes'), `The notice names the age, got ${notice}`);
        assert.equal(await page.locator('#tape .tile').count(), 4);
        assert.equal(await page.locator('[data-focus-key="tile:i95-nb"] .tile-state').innerText(), 'Last known', 'A delayed snapshot is not shown as live');
        assert.equal(await page.locator('[data-focus-key="tile:i95-nb"]').getAttribute('data-open'), 'false');
        assert.ok((await page.locator('#chart-subtitle').innerText()).includes('Feed delayed: showing the last known prices'));
        assert.ok((await page.locator('#strip-subtitle').innerText()).includes('Last known toll for each stretch'));
        assert.equal(await page.locator('[data-focus-key="tile:i66-wb"] .tile-state').innerText(), 'Not tolled now');
        await noOverflow(page);
      }, { at: generatedAt + 42 * 60000, setup: () => { markets.body = JSON.stringify({ ...fixture, simulated: false }); } });

      await marketsFlow(`markets-${size}-no-candles-yet`, viewport, async page => {
        await page.locator('#tape .tile').first().waitFor();
        await page.locator('[data-focus-key="tile:i66-wb"]').click();
        assert.equal(await page.locator('#readout').innerText(), 'No prices in this period yet');
        assert.equal(await page.locator('#candle-rows tr').count(), 0);
        assert.ok(await page.locator('#mover-rows tr').count() > 0, 'The rest of the page still renders');
        assert.ok((await page.locator('#heat-subtitle').innerText()).endsWith('last 12 weeks'));
        await page.locator('[data-focus-key="tile:i95-nb"]').click();
        assert.ok((await page.locator('#readout').innerText()).includes('Open'));
        await noOverflow(page);
      }, { setup: () => { markets.body = JSON.stringify({ ...fixture, symbols: fixture.symbols.map(symbol => symbol.id === 'i66-wb' ? { ...symbol, last: null, candles: { m30: [], h1: [], d1: [] } } : symbol) }); } });

      await marketsFlow(`markets-${size}-feed-unavailable-after-a-good-render`, viewport, async page => {
        await page.locator('#tape .tile').first().waitFor(); await chartRendered(page);
        markets.status = 503;
        await page.clock.fastForward(60000);
        await page.locator('#feed-state:has-text("Feed unavailable")').waitFor();
        const notice = await feedState(page).innerText();
        assert.ok(notice.includes('last good snapshot'), notice);
        assert.equal(await page.locator('#tape .tile').count(), 4, 'The last good render stays');
        assert.equal(await page.locator('#chart-title').innerText(), 'I95·NB · I-95 / I-395 Express, northbound');
        assert.equal(await page.locator('#feed-error').isVisible(), false);
        markets.status = 200;
        await page.clock.fastForward(60000);
        await page.locator('#feed-state').waitFor({ state: 'hidden' });
        await noOverflow(page);
      });

      await marketsFlow(`markets-${size}-first-fetch-fails`, viewport, async page => {
        await page.locator('#feed-error').waitFor();
        assert.ok((await page.locator('#feed-error').innerText()).includes('Toll prices are unavailable'));
        assert.equal(await page.locator('#market-body').isVisible(), false);
        await ready(page);
        await page.locator('#message').fill('Is I-66 tolled today?');
        assert.equal(await page.locator('#message').inputValue(), 'Is I-66 tolled today?');
        assert.equal(await page.locator('#starter-wrap').isVisible(), true);
        await noOverflow(page);
      }, { setup: () => { markets.status = 503; } });

      const branching = [
        { from: 'Washington / Pentagon', to: 'Shirlington Circle', price: 8.25 },
        { from: 'Washington / Pentagon', to: 'I-395 near Edsall Rd', price: 10.75 },
        { from: 'I-395 near Edsall Rd', to: 'I-95 near Franconia-Springfield Pkwy', price: 6.1 },
      ];
      await marketsFlow(`markets-${size}-opens-on-a-live-corridor-and-fits`, viewport, async page => {
        await page.locator('#tape .tile').first().waitFor(); await chartRendered(page);
        assert.equal(await page.locator('[data-focus-key="tile:i95-nb"]').getAttribute('data-open'), 'false');
        assert.equal(await page.locator('[data-focus-key="tile:i95-sb"]').getAttribute('aria-pressed'), 'true', 'The page opens on a corridor with live prices');
        assert.deepEqual(await page.locator('#strip li .strip-name').allInnerTexts(), branching.map(stretch => `${stretch.from} → ${stretch.to}`), 'Stretches that branch name both ends');
        assert.deepEqual(await page.locator('#strip li .strip-price').allInnerTexts(), branching.map(stretch => dollars(stretch.price)));
        const [from, to] = (await page.locator('#chart').getAttribute('data-range') ?? '').split(',').map(Number);
        assert.ok(to - from < 110, `The chart opens on the latest candles, not ${from} to ${to}`);
        const layout = await page.evaluate(() => {
          const browser = /** @type {Window} */ (/** @type {unknown} */ (globalThis));
          /** @param {string} selector */
          const all = selector => /** @type {HTMLElement[]} */ ([...browser.document.querySelectorAll(selector)]);
          return {
            clipped: all('.market-grid .table-scroll').map(box => box.scrollWidth - box.clientWidth),
            crookedRows: all('#mover-rows tr').filter(row => new Set([...row.children].map(cell => Math.round(cell.getBoundingClientRect().bottom))).size > 1).length,
            coveredDays: all('#heatmap tbody tr').filter(row => {
              const range = browser.document.createRange();
              range.selectNodeContents(row.children[0]);
              return range.getBoundingClientRect().right > row.children[1].getBoundingClientRect().left;
            }).length,
            wrappedPrices: all('.tile-last').filter(price => price.clientHeight > 1.5 * parseFloat(browser.getComputedStyle(price).lineHeight) || price.scrollWidth > price.clientWidth).length,
          };
        });
        assert.deepEqual(layout, { clipped: [0, 0], crookedRows: 0, coveredDays: 0, wrappedPrices: 0 });
        await page.locator('[data-focus-key="tile:i95-nb"]').click();
        await page.clock.fastForward(60000);
        assert.equal(await page.locator('[data-focus-key="tile:i95-nb"]').getAttribute('aria-pressed'), 'true', 'A refresh keeps the chosen corridor');
        await noOverflow(page);
      }, { setup: () => {
        const northbound = symbolOf('i95-nb');
        markets.body = JSON.stringify({ ...fixture, symbols: fixture.symbols.map(symbol =>
          symbol.id === 'i95-nb' ? { ...symbol, priced_now: false, stretches: [] }
            : symbol.id === 'i95-sb' ? { ...symbol, priced_now: true, last: northbound.last, usual_now: northbound.usual_now, stretches: branching }
              : symbol), movers: fixture.movers.map((mover, index) => ({ ...mover, symbol: 'i95-sb', ...branching[index % branching.length], price: 48.95 })) });
      } });

      await marketsFlow(`markets-${size}-refresh-keeps-place`, viewport, async page => {
        await page.locator('#tape .tile').first().waitFor(); await chartRendered(page);
        await page.locator('[data-focus-key="tile:i66-eb"]').click();
        await page.getByRole('button', { name: '1 hour', exact: true }).click();
        const box = await page.locator('#chart').boundingBox(); assert.ok(box);
        const middle = { x: box.x + box.width / 2, y: box.y + box.height / 2 };
        await page.mouse.move(middle.x, middle.y); await page.mouse.down();
        await page.mouse.move(middle.x + box.width / 3, middle.y, { steps: 10 }); await page.mouse.up();
        /** @param {string | null} text */
        const range = text => { assert.ok(text); return text.split(',').map(Number); };
        const before = range(await page.locator('#chart').getAttribute('data-range'));
        await page.locator('[data-focus-key="tile:i66-eb"]').focus();
        const refreshed = new Date(generatedAt + 60000).toISOString().replace('.000Z', 'Z');
        markets.body = JSON.stringify({ ...fixture, generated_at: refreshed });
        const requests = markets.requests;
        await page.clock.fastForward(60000);
        await page.locator('#banner:has-text("7:01")').waitFor();
        assert.equal(markets.requests, requests + 1);
        assert.equal(await page.locator('[data-focus-key="tile:i66-eb"]').getAttribute('aria-pressed'), 'true');
        assert.deepEqual(await page.locator('#intervals [aria-pressed="true"]').allTextContents(), ['1 hour']);
        assert.equal(await page.locator('#chart-title').innerText(), 'I66·EB · I-66 Inside the Beltway, eastbound');
        const after = range(await page.locator('#chart').getAttribute('data-range'));
        assert.ok(Math.abs(after[0] - before[0]) < 0.6 && Math.abs(after[1] - before[1]) < 0.6, `The chart keeps its scroll position: ${before} then ${after}`);
        assert.equal(await page.locator('[data-focus-key="tile:i66-eb"]').evaluate(node => node === node.ownerDocument.activeElement), true, 'Keyboard focus stays on the tile');
        await noOverflow(page);
      });
    }
  } finally { await browser.close(); server.closeAllConnections(); server.close(); }
})().catch(error => { console.error(error); process.exit(1); });
