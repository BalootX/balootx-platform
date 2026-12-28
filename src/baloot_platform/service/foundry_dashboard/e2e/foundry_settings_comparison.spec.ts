import {expect, test, type Response} from '@playwright/test';

const registryPath = '/api/v1/configuration-registry';
const profilesPath = `${registryPath}/profiles`;
const comparePath = `${profilesPath}:compare`;
const family = 'performance';
const displayedTimestamp = '2026-01-15T12:00:00Z';

test.use({timezoneId: 'UTC'});

for (const width of [1280, 901, 390]) {
  const mobile = width === 390;
  test(`Settings comparison identifies both revisions at ${width}px ${mobile ? '@mobile' : 'with keyboard'}`, async ({page}, testInfo) => {
    if (!mobile) await page.setViewportSize({width, height: 900});
    const resolved = await page.request.get(`${registryPath}/resolve`);
    expect(resolved.status()).toBe(200);
    const active = await resolved.json();
    const current = active.profileRevisions[family].revisionId;
    const references: string[] = [];
    // The shared fixture also contains revisions written by other Settings tests.
    // Use two real published room profiles with the active profile's version.
    for (const name of ['first', 'second']) {
      const created = await page.request.post('/api/v2/configuration/profiles', {data: {
        family,
        payload: active.profiles[family],
        scope: 'room',
        scopeKey: `foundry-comparison-${width}-${testInfo.repeatEachIndex}-${testInfo.retry}-${name}`,
        tenantId: 'fixture-settings-comparison',
        environment: 'fixture-settings',
        publish: true,
      }});
      expect(created.status()).toBe(201);
      references.push((await created.json()).revisionId);
    }
    await page.route(`**${profilesPath}?limit=1000`, async route => {
      const response = await route.fetch();
      const payload = await response.json();
      // Give just the two references the same displayed timestamp.
      for (const item of payload.items) {
        if (references.includes(item.revisionId)) item.updatedAt = displayedTimestamp;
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
    const revisionPicker = editor.locator('.revision-picker select');
    await expect(revisionPicker.locator(`option[value="${current}"]`)).toBeAttached();
    if (await revisionPicker.inputValue() !== current) await revisionPicker.selectOption(current);
    await expect(revisionPicker).toHaveValue(current);

    const picker = editor.getByRole('combobox', {name: 'قارن مع نسخة', exact: true});
    const trigger = editor.getByRole('button', {name: 'عرض الفروقات', exact: true});
    await expect(trigger).toBeEnabled();
    const showAll = editor.getByRole('button', {name: 'عرض كل النسخ', exact: true});
    if (await showAll.isVisible()) await showAll.click();
    const published = await picker.locator('option').evaluateAll((options, revisionIds) => options.flatMap((node, index) => {
      const option = node as HTMLOptionElement;
      return revisionIds.includes(option.value) ? [{id: option.value, label: option.text, index}] : [];
    }), references);
    expect(published.map(({id}) => id)).toEqual(expect.arrayContaining(references));
    const [first, second] = published;
    expect(new Set([current, first.id, second.id]).size).toBe(3);
    expect(first.label).toContain('منشور');
    expect(second.label).toContain('منشور');
    expect(first.label.replace(`\u2066${first.id}\u2069 · `, '')).toBe(
      second.label.replace(`\u2066${second.id}\u2069 · `, ''),
    );
    expect.soft(first.label).not.toBe(second.label);

    async function selectReference(revision: typeof first) {
      if (mobile) {
        await picker.selectOption(revision.id);
      } else {
        await picker.press('Home');
        for (let i = 0; i < revision.index; i += 1) await picker.press('ArrowDown');
      }
      await expect(picker).toHaveValue(revision.id);
    }

    async function activateCompare() {
      if (mobile) await trigger.tap();
      else {
        await picker.press('Tab');
        await expect(trigger).toBeFocused();
        await page.keyboard.press('Enter');
      }
    }

    const waitForComparison = () => page.waitForResponse(response => new URL(response.url()).pathname === comparePath);
    async function verifyReceipt(response: Response, reference: string) {
      expect(response.status()).toBe(200);
      const params = new URL(response.url()).searchParams;
      expect([params.get('left'), params.get('right')]).toEqual([reference, current]);
      const receipt = await response.json();
      expect([receipt.left.revisionId, receipt.right.revisionId]).toEqual([reference, current]);
    }

    for (const revision of [first, second]) {
      expect.soft(revision.label).toContain(`\u2066${revision.id}\u2069`);
      await selectReference(revision);
      await picker.scrollIntoViewIfNeeded();
      await page.screenshot({path: testInfo.outputPath(`picker-${revision.index}.png`)});
      if (width === 901) {
        const layout = await picker.evaluate(async (control: HTMLSelectElement) => {
          await document.fonts.ready;
          const pickerBounds = control.closest('label')!.getBoundingClientRect();
          const details = control.closest('label')!.querySelector('bdi[dir="ltr"]');
          const text = document.createRange();
          if (details) text.selectNodeContents(details);
          const lines = details ? Array.from(text.getClientRects()) : [];
          const style = getComputedStyle(control);
          const canvas = document.createElement('canvas').getContext('2d')!;
          canvas.font = style.font;
          return {
            viewportWidth: innerWidth,
            documentWidth: document.documentElement.scrollWidth,
            nativeTextSpace: control.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight),
            idTextWidth: canvas.measureText(control.value).width,
            shownId: details?.textContent ?? '',
            lineWidths: lines.map(line => line.width),
            textFits: lines.length > 0 && lines.every(line =>
              line.width > 0
              && line.left >= Math.max(0, pickerBounds.left)
              && line.right <= Math.min(innerWidth, pickerBounds.right)),
          };
        });
        await testInfo.attach(`picker-${revision.index}-layout`, {body: JSON.stringify(layout), contentType: 'application/json'});
        expect(layout).toMatchObject({viewportWidth: width, shownId: revision.id, textFits: true});
      }

      const responsePromise = waitForComparison();
      await activateCompare();
      await verifyReceipt(await responsePromise, revision.id);

      const drawer = page.getByRole('dialog', {name: 'مقارنة نسختين'});
      await expect(drawer).toBeVisible();
      expect.soft(await drawer.locator('dl dt').allTextContents()).toEqual(['قارن مع نسخة', 'نسخة الملف']);
      expect.soft(await drawer.locator('dl dd bdi[dir="ltr"]').allTextContents()).toEqual([revision.id, current]);
      if (width !== 901) {
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
      }
      await page.screenshot({path: testInfo.outputPath(`drawer-${revision.index}.png`)});
      await page.keyboard.press('Escape');
      await expect(drawer).toHaveCount(0);
      await expect(trigger).toBeFocused();
      expect(await trigger.evaluate(button => button.matches(':focus-visible'))).toBe(true);
    }

    await selectReference(first);
    const requested = Promise.withResolvers<void>();
    const release = Promise.withResolvers<void>();
    await page.route(`**${comparePath}?*`, async route => {
      requested.resolve();
      await release.promise;
      await route.continue();
    }, {times: 1});
    const superseded = waitForComparison();
    try {
      await activateCompare();
      await requested.promise;
      await picker.selectOption(second.id);
      await expect(picker).toHaveValue(second.id);
    } finally {
      release.resolve();
    }
    await verifyReceipt(await superseded, first.id);
  });
}
