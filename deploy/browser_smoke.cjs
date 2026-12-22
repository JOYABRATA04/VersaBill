/* Run against deploy.local_settings seeded by benchmark.py. Playwright is a test dependency. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {chromium} = require(process.env.MINTY_PLAYWRIGHT_MODULE || 'playwright');

async function profile() {
  const base = process.env.MINTY_SMOKE_ORIGIN || 'http://127.0.0.1:8765';
  assert.ok(['127.0.0.1', 'localhost'].includes(new URL(base).hostname), 'Use a local synthetic server.');
  const session = fs.readFileSync(process.env.MINTY_SMOKE_SESSION_FILE, 'utf8').trim();
  const executablePath = process.env.MINTY_CHROMIUM_EXECUTABLE || undefined;
  const browser = await chromium.launch({executablePath});
  try {
    for (const [width, height] of [[360, 800], [390, 844], [768, 1024], [1024, 768], [1440, 900]]) {
      const context = await browser.newContext({
        viewport: {width, height}, hasTouch: true, reducedMotion: 'reduce',
      });
      await context.route('**/*', route => new URL(route.request().url()).origin === base
        ? route.continue() : route.abort());
      const page = await context.newPage();
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      let response = await page.goto(base + '/main/auth/', {waitUntil: 'load'});
      assert.equal(response.status(), 200);
      const ignore = page.getByRole('button', {name: 'Ignore', exact: true});
      if (await ignore.isVisible()) await ignore.click();
      await page.locator('#staffTab').click();
      assert.equal(await page.locator('#staffTab').getAttribute('aria-pressed'), 'true');
      await page.locator('#adminTab').click();
      assert.equal(await page.locator('#adminTab').getAttribute('aria-pressed'), 'true');
      assert.equal(await page.locator('.text-link').first().getAttribute('href'), '/terms-of-service/');
      // Email is delivered only to the local test backend configured by deploy.local_settings.
      await page.locator('#signInEmail').fill(`fixture-${width}@example.test`);
      await page.locator('#consent').check();
      const requested = page.waitForResponse(r => r.url().includes('/auth/otp/request/'));
      await page.locator('#sendOtpBtn').click();
      assert.equal((await requested).status(), 200);
      await context.addCookies([{name:'sessionid', value:session, url:base}]);
      const headings = [];
      for (const route of ['orders', 'kitchen', 'customers', 'pos']) {
        response = await page.goto(base + '/main/' + route + '/', {waitUntil: 'load'});
        assert.equal(response.status(), 200);
        assert.ok(page.url().endsWith('/main/' + route + '/'));
        const overflow = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
        assert.ok(overflow <= 1, `${route} at ${width} has ${overflow}px overflow`);
        if (route !== 'pos') {
          headings.push(await page.locator('.page-container > .page-heading h1').evaluate(node => ({
            size: getComputedStyle(node).fontSize, family: getComputedStyle(node).fontFamily,
            color: getComputedStyle(node).color,
          })));
        }
        if (route === 'kitchen') {
          const queue = page.locator('[data-kitchen-queue]');
          await queue.evaluate(node => node.setAttribute('data-smoke-marker', 'retained'));
          const validate = page.waitForResponse(r => r.url().includes('fragment=queue'));
          await page.locator('[data-kitchen-refresh]').click();
          const refreshed = await validate;
          assert.equal(refreshed.status(), 304);
          assert.equal(await queue.getAttribute('data-smoke-marker'), 'retained');
        }
        if (route === 'pos') {
          await page.locator('[data-pos-add]').first().waitFor();
          assert.equal(await page.locator('[data-pos-add]').count(), 48);
          if (width <= 900) {
            await page.locator('[data-pos-add]').first().click();
            await page.locator('#mobileCartOpen').click();
            assert.equal(await page.locator('#mobileCartOpen').getAttribute('aria-expanded'), 'true');
          }
        }
      }
      assert.deepEqual(headings[0], headings[1]);
      assert.deepEqual(headings[1], headings[2]);
      const catalogRequests = await page.evaluate(() => performance.getEntriesByType('resource')
        .filter(entry => entry.name.includes('/main/pos/products/?outlet_id=')).length);
      response = await page.goto(base + '/main/print-settings/', {waitUntil: 'load'});
      assert.equal(response.status(), 200);
      for (const paper of ['58mm', '80mm', 'A5', 'A4']) {
        const type = paper.endsWith('mm') ? 'thermal' : 'regular';
        await page.locator(`[data-bill-type="${type}"]`).click();
        await page.locator('#paperSize').selectOption(paper);
        assert.equal(await page.locator('#printReceipt').getAttribute('data-paper'), paper);
        const overflow = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
        assert.ok(await page.locator('#printReceipt').evaluate(node => node.getBoundingClientRect().width <= node.parentElement.clientWidth + 1), 'Receipt exceeds preview');
        assert.ok(overflow <= 1, `Print settings ${paper} at ${width} has ${overflow}px overflow`);
      }
      assert.deepEqual(errors, []);
      console.log(JSON.stringify({width, height, heading: headings[0], catalogRequests, result: 'passed'}));
      await context.close();
    }
  } finally {
    await browser.close();
  }
}

profile().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
