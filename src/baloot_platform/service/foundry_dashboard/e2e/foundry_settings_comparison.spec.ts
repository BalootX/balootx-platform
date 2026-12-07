import {expect, test} from '@playwright/test';

const profilesPath = '/api/v1/configuration-registry/profiles';
const comparePath = `${profilesPath}:compare`;
const displayedTimestamp = '2026-01-15T12:00:00Z';

test.use({timezoneId: 'UTC'});

for (const mobile of [false, true]) {
  test(`Settings comparison identifies both revisions ${mobile ? '@mobile' : 'with keyboard'}`, async ({page}, testInfo) => {
    if (!mobile) await page.setViewportSize({width: 1280, height: 900});
    await page.route(`**${profilesPath}?limit=1000`, async route => {
      const response = await route.fetch();
      const payload = await response.json();
      // Put the existing Performance seed rows in the same displayed minute.
      // Keep their stored identities and the real comparison reads.
      for (const item of payload.items) {
        if (item.family === 'performance') item.updatedAt = displayedTimestamp;
      }
      await route.fulfill({response, json: payload});
    });

    await page.goto('/configuration-studio');
    const familyPicker = page.locator('.family-select select');
    const performance = familyPicker.locator('option[value="performance"]');
    const familyName = (await performance.textContent())!.trim();
    if (mobile) await familyPicker.selectOption('performance');
    else await page.locator('.family-nav').getByRole('button', {name: familyName}).press('Enter');

    const editor = page.locator('.config-governance');
    const picker = editor.getByRole('combobox', {name: 'قارن مع نسخة', exact: true});
    const trigger = editor.getByRole('button', {name: 'عرض الفروقات', exact: true});
    await expect(trigger).toBeEnabled();
    const current = await editor.locator('.revision-picker select').inputValue();
    await expect(picker.locator('option').filter({hasText: 'منشور'}).nth(1)).toBeAttached();
    const published = await picker.locator('option').evaluateAll(options => options.flatMap((node, index) => {
      const option = node as HTMLOptionElement;
      return option.text.includes('منشور') ? [{id: option.value, label: option.text, index}] : [];
    }));
    expect(published.length).toBeGreaterThanOrEqual(2);
    const [first, second] = published;
    expect(new Set([current, first.id, second.id]).size).toBe(3);
    expect(first.label.replace(`\u2066${first.id}\u2069 · `, '')).toBe(
      second.label.replace(`\u2066${second.id}\u2069 · `, ''),
    );
    expect.soft(first.label).not.toBe(second.label);

    const requested = Promise.withResolvers<void>();
    const release = Promise.withResolvers<void>();
    await page.route(`**${comparePath}?*`, async route => {
      requested.resolve();
      await release.promise;
      await route.continue();
    }, {times: 1});

    for (const revision of [first, second]) {
      expect.soft(revision.label).toContain(`\u2066${revision.id}\u2069`);
      if (mobile) {
        await picker.selectOption(revision.id);
      } else {
        await picker.press('Home');
        for (let i = 0; i < revision.index; i += 1) await picker.press('ArrowDown');
      }
      await expect(picker).toHaveValue(revision.id);
      await picker.scrollIntoViewIfNeeded();
      await page.screenshot({path: testInfo.outputPath(`picker-${revision.index}.png`)});

      const responsePromise = page.waitForResponse(response => new URL(response.url()).pathname === comparePath);
      if (mobile) await trigger.tap();
      else {
        await picker.press('Tab');
        await expect(trigger).toBeFocused();
        await page.keyboard.press('Enter');
      }
      if (revision === first) {
        try {
          await requested.promise;
          await picker.selectOption(second.id);
          await expect(picker).toHaveValue(second.id);
        } finally {
          release.resolve();
        }
      }

      const response = await responsePromise;
      expect(response.status()).toBe(200);
      const params = new URL(response.url()).searchParams;
      expect([params.get('left'), params.get('right')]).toEqual([revision.id, current]);
      const receipt = await response.json();
      expect([receipt.left.revisionId, receipt.right.revisionId]).toEqual([revision.id, current]);

      const drawer = page.getByRole('dialog', {name: 'مقارنة نسختين'});
      await expect(drawer).toBeVisible();
      expect.soft(await drawer.locator('dl dt').allTextContents()).toEqual(['قارن مع نسخة', 'نسخة الملف']);
      expect.soft(await drawer.locator('dl dd bdi[dir="ltr"]').allTextContents()).toEqual([revision.id, current]);
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(mobile ? 390 : 1280);
      await page.screenshot({path: testInfo.outputPath(`drawer-${revision.index}.png`)});
      await page.keyboard.press('Escape');
      await expect(drawer).toHaveCount(0);
      await expect(trigger).toBeFocused();
      expect(await trigger.evaluate(button => button.matches(':focus-visible'))).toBe(true);
    }
  });
}
