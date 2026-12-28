import {expect, test} from '@playwright/test';
import {nativeResearchBundleRevision} from './nativeResearchBundle';

const runCode = (ordinal: number) => `RUN-${String(ordinal).padStart(12, 'A')}`;
const recipeCode = 'RCP-DESIGN-SYNTHETIC';
const detailsLabel = 'تفاصيل عملية البحث';

for (const touch of [false, true]) {
  test(`${touch ? '@mobile ' : ''}opens the selected older run audit with zero results`, async ({page}, testInfo) => {
    if (!touch) await page.setViewportSize({width: 1280, height: 900});
    const runs = Array.from({length: 10}, (_, index) => ({
      runCode: runCode(10 - index), recipeCode, status: index === 0 ? 'running' : 'completed',
      progress: index === 0 ? 0 : 1, resultCount: 0, qualifiedCount: 0, quarantineCount: 0,
      scenarioStatus: 'satisfied',
    }));
    let latestFinished = false;
    const refreshedRuns = [{...runs[0], status: 'completed', progress: 1}, ...runs.slice(1, -1)];
    await page.route((url) => url.pathname === '/api/v2/research-runs', (route) =>
      route.fulfill({json: {items: latestFinished ? refreshedRuns : runs}}));
    for (const run of runs) {
      const runPath = `/api/v2/research-runs/${run.runCode}`;
      await page.route((url) => url.pathname === runPath, (route) =>
        route.fulfill({json: {...run, status: latestFinished ? 'completed' : run.status,
          scenarioSearchStatus: 'satisfied', scenarioYieldCounts: {attempted: 1}}}));
      await page.route((url) => url.pathname === `${runPath}/stats`, (route) =>
        route.fulfill({json: {}}));
    }
    await page.route((url) => url.pathname === `/api/v2/research-recipes/${recipeCode}`, (route) =>
      route.fulfill({json: {schemaVersion: 4, code: recipeCode, sha256: 'b'.repeat(64),
        lifecycleStatus: 'published', status: 'published', configuration: {bundleVersion: '24.0.0'}}}));
    await page.route((url) => url.pathname === '/api/v2/research-results', (route) =>
      route.fulfill({json: {items: [], total: 0, groups: []}}));

    await page.goto('/foundry?section=research');
    const bundle = page.locator('#research-bundle-select');
    await bundle.selectOption(await nativeResearchBundleRevision(page, bundle));
    const filters = page.locator('#scenario-results');
    const selector = filters.getByRole('combobox', {name: 'تشغيل البحث', exact: true, includeHidden: true});
    const opener = filters.getByRole('button', {name: detailsLabel, exact: true, includeHidden: true});
    const runRows = page.locator('section.panel').filter({
      has: page.getByRole('heading', {name: 'عمليات البحث', exact: true}),
    }).getByRole('button');
    await expect(selector.locator('option')).toHaveCount(11);
    await expect(runRows).toHaveCount(8);
    await expect(selector).toHaveValue(runCode(10));
    await expect(opener).toHaveCount(0);

    await selector.selectOption(runCode(3));
    await expect(opener).toHaveCount(0);
    const visibleRun = runRows.getByText(runCode(3), {exact: true});
    if (touch) await visibleRun.tap();
    else await visibleRun.click();
    const drawer = page.getByRole('dialog');
    const audit = drawer.locator('.audit-details pre');
    const expectAuditReceipt = async (code: string) => {
      await expect(drawer.getByRole('heading', {name: `${detailsLabel} · ${code}`})).toBeVisible();
      await expect(drawer.locator('.research-run-details')).toBeVisible();
      await drawer.getByText('بيانات التدقيق', {exact: true}).click();
      expect(JSON.parse(await audit.innerText()).run)
        .toMatchObject({runCode: code, resultCount: 0, scenarioYieldCounts: {attempted: 1}});
    };
    await expect(drawer.getByRole('heading', {name: `${detailsLabel} · ${runCode(3)}`})).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(drawer).toBeHidden();

    for (const ordinal of [2, 1]) {
      const code = runCode(ordinal);
      await expect(runRows.getByText(code, {exact: true})).toHaveCount(0);
      const response = page.waitForResponse((item) => {
        const url = new URL(item.url());
        return url.pathname === '/api/v2/research-results' && url.searchParams.get('runCode') === code;
      });
      await selector.selectOption(code);
      expect(await (await response).json()).toMatchObject({total: 0});
      await expect(opener).toBeVisible({timeout: 5000});
      await expect(drawer).toHaveCount(0);
      const target = (await opener.boundingBox())!;
      const select = (await selector.boundingBox())!;
      expect(target.width).toBeGreaterThanOrEqual(44);
      expect(target.height).toBeGreaterThanOrEqual(44);
      expect(target.x + target.width).toBeLessThanOrEqual(select.x);
      expect(target.y).toBeLessThan(select.y + select.height);
      expect(await selector.evaluate((element) => {
        const intrinsic = element.cloneNode(true) as HTMLSelectElement;
        intrinsic.style.cssText = 'position:absolute;visibility:hidden;inline-size:max-content';
        element.after(intrinsic);
        const fits = element.clientWidth >= intrinsic.clientWidth;
        intrinsic.remove();
        return fits;
      }), 'the selector can display a full run code').toBe(true);
      expect(await page.locator('html').evaluate((html) => [html.lang, html.dir, html.scrollWidth]))
        .toEqual(['ar', 'rtl', touch ? 390 : 1280]);

      if (!touch && ordinal === 1) {
        for (const width of [980, 981, 1024]) {
          await page.setViewportSize({width, height: 900});
          await opener.scrollIntoViewIfNeeded();
          const group = filters.getByRole('combobox', {name: 'تجميع النتائج حسب', exact: true});
          const groupBounds = (await group.boundingBox())!;
          const measured = await opener.evaluate((button, adjacent) => {
            const {left, top, right, bottom, width, height} = button.getBoundingClientRect();
            const slot = button.parentElement!.getBoundingClientRect();
            const sharedWidth = Math.max(0, Math.min(right, adjacent.x + adjacent.width) - Math.max(left, adjacent.x));
            const sharedHeight = Math.max(0, Math.min(bottom, adjacent.y + adjacent.height) - Math.max(top, adjacent.y));
            const hits = [left + 2, (left + right) / 2, right - 2].map((x) =>
              button.contains(document.elementFromPoint(x, (top + bottom) / 2)));
            return {
              button: {left, top, right, bottom, width, height},
              slot: {left: slot.left, right: slot.right},
              group: adjacent,
              overlap: sharedWidth * sharedHeight,
              hits,
            };
          }, groupBounds);
          await testInfo.attach(`audit-layout-${width}`, {
            body: JSON.stringify(measured, null, 2), contentType: 'application/json',
          });
          expect.soft(measured.button.width).toBeGreaterThanOrEqual(44);
          expect.soft(measured.button.height).toBeGreaterThanOrEqual(44);
          expect.soft(measured.button.left).toBeGreaterThanOrEqual(measured.slot.left);
          expect.soft(measured.button.right).toBeLessThanOrEqual(measured.slot.right);
          expect.soft(measured.overlap).toBe(0);
          expect.soft(measured.hits).toEqual([true, true, true]);
        }
        await page.setViewportSize({width: 1280, height: 900});
      }
      if (!touch) {
        await selector.focus();
        await page.keyboard.press('Tab');
        await expect(opener).toBeFocused();
      }
      if (ordinal === 1) {
        await opener.scrollIntoViewIfNeeded();
        const path = testInfo.outputPath('selected-run.png');
        await page.screenshot({path});
        await testInfo.attach('selected-run', {path});
      }
      if (touch) await opener.tap();
      else await page.keyboard.press('Enter');
      await expectAuditReceipt(code);
      if (ordinal === 1) {
        await audit.scrollIntoViewIfNeeded();
        const path = testInfo.outputPath('run-audit.png');
        await page.screenshot({path});
        await testInfo.attach('run-audit', {path});
      }
      await page.keyboard.press('Escape');
      await expect(drawer).toBeHidden();
      await expect(opener).toBeFocused();
      await expect(selector).toHaveValue(code);
    }

    // A running list entry finishing triggers the normal refresh while the older audit is open.
    if (touch) await opener.tap();
    else await page.keyboard.press('Enter');
    await expectAuditReceipt(runCode(1));
    latestFinished = true;
    await expect(selector.locator(`option[value="${runCode(1)}"]`)).toHaveCount(0);
    await expect(page.locator('.scenario-live-candidates')).toHaveCount(0);
    await expect(opener).toHaveCount(0);
    await expect(drawer.getByRole('heading', {name: `${detailsLabel} · ${runCode(1)}`})).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(drawer).toBeHidden();
    await expect(selector).toBeFocused({timeout: 5000});
    await selector.selectOption(runCode(2));
    await expect(opener).toBeVisible();
    await selector.selectOption('');
    await expect(opener).toHaveCount(0);
  });
}
