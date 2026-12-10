import {expect, test, type Page} from '@playwright/test';
import {selectChallenge} from './settingsFamily';

const profiles = '**/api/v1/configuration-registry/profiles?*';
const defaultSchemaPath = '/api/v2/configuration/profile-schemas/rules';
const retryLabel = 'أعد تحميل ملفات الإعدادات';
const accessGuidance = 'لا تملك صلاحية عرض ملفات الإعدادات. اطلب صلاحية الوصول من مسؤول النظام.';
const rawAccessError = 'missing required scope: baloot.config.admin';

async function openSettings(page: Page, width: number) {
  const response = await page.goto('/configuration-studio');
  expect(response?.request().redirectedFrom()?.url()).toMatch(/\/configuration-studio$/);
  await expect(page).toHaveURL(/\/foundry\?section=settings$/);
  await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
  await expect(page.locator('html')).toHaveAttribute('lang', /^ar/);
  expect(await page.evaluate(() => window.innerWidth)).toBe(width);
}

async function expectUnavailableEditor(page: Page) {
  await expect(page.getByRole('button', {name: 'حفظ كمسودة', exact: true})).toBeDisabled();
  await expect(page.getByPlaceholder('أدخل مفتاح الإدارة وقت الحفظ')).toBeDisabled();
  await expect(page.getByRole('combobox', {name: 'نسخة الملف', exact: true})).toHaveCount(0);
}

for (const mode of ['desktop', '@mobile']) {
  const mobile = mode === '@mobile';
  const width = mobile ? 390 : 1280;

  test(`served Settings recovers from a delayed 503 ${mode}`, async ({page}, testInfo) => {
    const first = Promise.withResolvers<void>();
    const retryRequest = Promise.withResolvers<void>();
    const releaseSchema = Promise.withResolvers<void>();
    let requests = 0;
    await page.route(profiles, async (route) => {
      requests++;
      if (requests === 1) {
        await first.promise;
        await route.fulfill({status: 503, json: {detail: 'Synthetic profile list unavailable'}});
      } else {
        await retryRequest.promise;
        await route.continue();
      }
    });
    // An independent dashboard read also fails. Its notice belongs to the app shell.
    const otherNotice = 'تعذّر تحميل حملات التوليد.';
    await page.route('**/api/v2/campaigns?*', route =>
      route.fulfill({status: 503, json: {detail: otherNotice}}));
    await page.route(`**${defaultSchemaPath}`, async route => {
      await releaseSchema.promise;
      await route.continue();
    });

    const pending = page.waitForRequest(profiles);
    await openSettings(page, width);
    await pending;
    const settings = page.locator('.settings-layout');
    const editor = settings.locator('.config-editor');
    const notice = page.locator('.notice-region');
    await expect(editor.getByText('جاري فتح الملف', {exact: true})).toBeVisible();
    await expect(page.getByRole('button', {name: 'حفظ كمسودة', exact: true})).toBeDisabled();
    await expect(notice.getByText(otherNotice, {exact: true})).toBeVisible();
    first.resolve();

    const alert = settings.getByRole('alert');
    await expect(alert).toHaveText('تعذّر تحميل ملفات الإعدادات.');
    await expect(editor.getByText('جاري فتح الملف', {exact: true})).toHaveCount(0);
    await expectUnavailableEditor(page);
    await expect(page.getByText('Synthetic profile list unavailable', {exact: true})).toHaveCount(0);
    await expect(notice.getByText(otherNotice, {exact: true})).toBeVisible();
    const retry = settings.getByRole('button', {name: retryLabel, exact: true});
    await expect(retry).toBeEnabled();
    await retry.scrollIntoViewIfNeeded();
    await page.screenshot({path: testInfo.outputPath('audit-settings-profiles-503.png')});

    const retryStarted = page.waitForRequest(profiles);
    if (mobile) await retry.tap();
    else {
      await expect(alert).toBeFocused();
      await page.keyboard.press('Tab');
      await expect(retry).toBeFocused();
      await page.keyboard.press('Enter');
    }
    await retryStarted;
    await expect(retry).toBeDisabled();
    await expect(settings.getByRole('status')).toHaveText('جاري تحميل ملفات الإعدادات…');
    await expectUnavailableEditor(page);
    const retryResponse = page.waitForResponse(response => response.request().method() === 'GET'
      && new URL(response.url()).pathname === '/api/v1/configuration-registry/profiles');
    const defaultSchema = page.waitForRequest(`**${defaultSchemaPath}`);
    retryRequest.resolve();

    expect((await retryResponse).status()).toBe(200);
    await defaultSchema;
    await expect(alert).toBeEmpty();
    await expect(retry).toBeDisabled();
    await expect(editor.getByPlaceholder('أدخل مفتاح الإدارة وقت الحفظ')).toBeDisabled();
    releaseSchema.resolve();
    await expect(retry).toHaveCount(0);
    if (!mobile) await expect(settings.getByRole('complementary', {name: 'كل الإعدادات'})).toBeFocused();
    await expect(notice.getByText(otherNotice, {exact: true})).toBeVisible();
    await selectChallenge(page);
    await expect(editor.locator('.config-header h2')).toContainText('التحديات');
    await expect(editor.getByRole('combobox', {name: 'نسخة الملف', exact: true})).toBeEnabled();
    await expect(page.getByPlaceholder('أدخل مفتاح الإدارة وقت الحفظ')).toBeEnabled();
    expect(requests).toBe(2);
  });

  test(`served Settings explains a 403 and keeps the editor unavailable ${mode}`, async ({page}, testInfo) => {
    await page.route(profiles, route => route.fulfill({status: 403, json: {detail: rawAccessError}}));
    await openSettings(page, width);

    const settings = page.locator('.settings-layout');
    const alert = settings.getByRole('alert');
    await expect(alert).toHaveText(accessGuidance);
    await expect(settings.getByRole('button', {name: retryLabel, exact: true})).toHaveCount(0);
    await expect(settings.getByText('جاري فتح الملف', {exact: true})).toHaveCount(0);
    await expect(page.getByText(rawAccessError, {exact: true})).toHaveCount(0);
    await expectUnavailableEditor(page);
    await alert.scrollIntoViewIfNeeded();
    await page.screenshot({path: testInfo.outputPath('audit-settings-profiles-403.png')});
  });
}

test.describe('without an operator credential', () => {
  test.use({extraHTTPHeaders: {}});

  for (const mode of ['desktop', '@mobile']) {
    test(`served Settings localizes the guest access refusal ${mode}`, async ({page}) => {
      const response = page.waitForResponse('**/api/v2/domain-capabilities');
      await openSettings(page, mode === '@mobile' ? 390 : 1280);

      expect((await response).status()).toBe(403);
      await expect(page.locator('.settings-layout').getByRole('alert')).toHaveText(accessGuidance);
      await expect(page.locator('.notice-region')).toContainText('بعض بيانات لوحة التحكم غير متاحة بصلاحياتك الحالية.');
      await expect(page.getByText(rawAccessError, {exact: true})).toHaveCount(0);
      await expectUnavailableEditor(page);
    });
  }
});

const detailPath = /\/api\/v1\/configuration-registry\/profiles\/[^/?]+$/;
const trustedRefusal = 'trusted hidden-information access is not enabled';
const dashboardGuidance = 'بعض بيانات لوحة التحكم غير متاحة بصلاحياتك الحالية.';
const loadError = 'تعذّر تحميل ملفات الإعدادات.';
const campaignError = 'تعذّر تحميل حملات التوليد.';
const check = expect.configure({timeout: 7000});

async function activateRetry(page: Page, mobile: boolean) {
  const retry = page.getByRole('button', {name: retryLabel, exact: true});
  if (mobile) await retry.tap();
  else {
    await page.keyboard.press('Tab');
    await check(retry).toBeFocused();
    await page.keyboard.press('Enter');
  }
}

for (const mode of ['desktop', '@mobile']) {
  const mobile = mode === '@mobile';
  const width = mobile ? 390 : 1280;

  test(`review: keeps retry available through the revision read ${mode}`, async ({page}) => {
    const first = Promise.withResolvers<void>();
    let registryReads = 0;
    const detailIds: string[] = [];
    await page.route(profiles, route => {
      registryReads++;
      return route.continue();
    });
    await page.route(detailPath, async route => {
      detailIds.push(new URL(route.request().url()).pathname);
      if (detailIds.length === 1) await first.promise;
      if (detailIds.length <= 2) {
        return route.fulfill({status: 503, json: {detail: 'Synthetic detail read unavailable'}});
      }
      return route.continue();
    });
    const detail = page.waitForRequest(detailPath);
    await openSettings(page, width);
    await detail;
    const alert = page.locator('.settings-layout').getByRole('alert');
    await check(alert).toBeAttached();
    await check(alert).toBeEmpty();
    first.resolve();

    for (let attempt = 0; attempt < 2; attempt++) {
      await check(alert).toHaveText(loadError);
      await check(alert).toBeFocused();
      await expectUnavailableEditor(page);
      const nextDetail = page.waitForResponse(detailPath);
      await activateRetry(page, mobile);
      expect((await nextDetail).status()).toBe(attempt === 0 ? 503 : 200);
    }
    await check(alert).toBeEmpty();
    await check(page.getByRole('complementary', {name: 'كل الإعدادات'})).toBeFocused();
    await check(page.getByRole('combobox', {name: 'نسخة الملف', exact: true})).toBeEnabled();
    await expect(page.getByText('Synthetic detail read unavailable', {exact: true})).toHaveCount(0);
    expect(new Set(detailIds).size).toBe(1);
    expect(registryReads).toBe(1);
  });

  test(`review: focuses the rendered access guidance if revision retry is refused ${mode}`, async ({page}, testInfo) => {
    let registryReads = 0;
    await page.route(profiles, route => ++registryReads === 1
      ? route.fulfill({status: 503, json: {detail: 'Synthetic profile list unavailable'}})
      : route.continue());
    await page.route(detailPath, route => route.fulfill({status: 403, json: {detail: trustedRefusal}}));
    await page.route('**/api/v2/foundry-profile', route =>
      route.fulfill({status: 403, json: {detail: trustedRefusal}}));
    await page.addInitScript(() => {
      document.addEventListener('focusin', ({target}) => {
        if (target instanceof HTMLElement && target.matches('.settings-load-feedback [role="alert"]')) {
          target.dataset.textAtFocus = target.textContent ?? '';
        }
      });
    });
    await openSettings(page, width);
    const alert = page.locator('.settings-layout').getByRole('alert');
    await check(alert).toHaveText(loadError);
    if (!mobile) await check(alert).toBeFocused();
    await activateRetry(page, mobile);

    await check(alert).toHaveText(accessGuidance);
    await check(alert).toBeFocused();
    await expect(alert).toHaveAttribute('data-text-at-focus', accessGuidance);
    await expect(page.getByRole('button', {name: retryLabel, exact: true})).toHaveCount(0);
    await expect(page.getByText(trustedRefusal, {exact: true})).toHaveCount(0);
    await check(page.locator('.notice-region')).toContainText(dashboardGuidance);
    await expectUnavailableEditor(page);
    await page.screenshot({path: testInfo.outputPath('audit-settings-revision-refused.png')});
  });

  for (const firstStatus of [503, 403]) {
    test(`review: a ${firstStatus} arriving first preserves access guidance and campaign notice ${mode}`, async ({page}) => {
      const unavailable = Promise.withResolvers<void>();
      const forbidden = Promise.withResolvers<void>();
      await page.route(profiles, async route => {
        await unavailable.promise;
        return route.fulfill({status: 503, json: {detail: 'Synthetic profile list unavailable'}});
      });
      await page.route('**/api/v2/domain-capabilities', async route => {
        await forbidden.promise;
        return route.fulfill({status: 403, json: {detail: trustedRefusal}});
      });
      await page.route('**/api/v2/foundry-profile', async route => {
        await forbidden.promise;
        return route.fulfill({status: 403, json: {detail: rawAccessError}});
      });
      await page.route('**/api/v2/campaigns?*', async route => {
        await unavailable.promise;
        return route.fulfill({status: 503, json: {detail: campaignError}});
      });
      const unavailableReads = Promise.all([
        page.waitForResponse(profiles), page.waitForResponse('**/api/v2/campaigns?*'),
      ]);
      const forbiddenReads = Promise.all([
        page.waitForResponse('**/api/v2/domain-capabilities'), page.waitForResponse('**/api/v2/foundry-profile'),
      ]);
      await openSettings(page, width);
      if (firstStatus === 503) {
        unavailable.resolve();
        await unavailableReads;
        try {
          await check(page.locator('.notice-region')).toContainText(campaignError);
          await check(page.getByRole('button', {name: retryLabel, exact: true})).toHaveCount(0);
        } finally {
          forbidden.resolve();
        }
      } else {
        forbidden.resolve();
        await forbiddenReads;
        unavailable.resolve();
      }
      await Promise.all([unavailableReads, forbiddenReads]);
      await check(page.locator('.settings-layout').getByRole('alert')).toHaveText(accessGuidance);
      await check(page.locator('.notice-region')).toContainText(campaignError);
      await expect(page.getByRole('button', {name: retryLabel, exact: true})).toHaveCount(0);
      await expect(page.getByText(trustedRefusal, {exact: true})).toHaveCount(0);
      await expectUnavailableEditor(page);
    });
  }

  test(`review: requires the current schema for typed and raw editing ${mode}`, async ({page}) => {
    const seedResponse = await page.request.get('/api/v1/configuration-registry/profiles', {
      params: {family: 'challenge', status: 'draft'},
    });
    const revisions = (await seedResponse.json()).items;
    const seed = revisions.find((item: {createdBy: string}) => item.createdBy === 'OPERATOR-E2E');
    expect(seed).toBeDefined();
    const challengeSchema = '**/api/v2/configuration/profile-schemas/challenge';
    const release = Promise.withResolvers<void>();
    const releaseOldRevision = Promise.withResolvers<void>();
    const draftDetail = `**/api/v1/configuration-registry/profiles/${seed.revisionId}`;
    let schemaReads = 0;
    const defaultSchema = page.waitForRequest(`**${defaultSchemaPath}`);
    await page.route(`**${defaultSchemaPath}`, () => {});
    await page.route(draftDetail, async route => {
      await releaseOldRevision.promise;
      return route.fulfill({status: 403, json: {detail: trustedRefusal}});
    }, {times: 1});
    await page.route(challengeSchema, async route => {
      if (++schemaReads === 1) {
        await release.promise;
        return route.fulfill({status: 503, json: {detail: 'Synthetic schema unavailable'}});
      }
      return route.continue();
    });
    await openSettings(page, width);
    const previousSchema = await defaultSchema;
    const canceled = page.waitForEvent('requestfailed', request => request === previousSchema);
    await selectChallenge(page);
    expect((await canceled).failure()?.errorText).toBe('net::ERR_ABORTED');
    const picker = page.getByRole('combobox', {name: 'نسخة الملف', exact: true});
    await expect(picker).toBeEnabled();
    const published = await picker.inputValue();
    const oldRevision = page.waitForRequest(draftDetail);
    await picker.selectOption(seed.revisionId);
    await oldRevision;
    await picker.selectOption(published);
    const staleRefusal = page.waitForResponse(draftDetail);
    releaseOldRevision.resolve();
    expect((await staleRefusal).status()).toBe(403);
    const currentDraft = page.waitForResponse(draftDetail);
    await picker.selectOption(seed.revisionId);
    expect((await currentDraft).status()).toBe(200);
    await expect(picker).toHaveValue(seed.revisionId);
    const editor = page.locator('.config-editor');
    await check(editor.getByPlaceholder('أدخل مفتاح الإدارة وقت الحفظ')).toBeDisabled();
    await check(editor.locator('.raw-json-fallback')).toHaveCount(0);
    await expect(editor.getByRole('button', {name: 'حفظ كمسودة', exact: true})).toBeDisabled();
    release.resolve();

    const alert = page.locator('.settings-layout').getByRole('alert');
    await check(alert).toHaveText(loadError);
    await expect(editor.locator('.raw-json-fallback')).toHaveCount(0);
    await activateRetry(page, mobile);
    const section = editor.locator('[data-config-path="confirmation"]');
    await section.locator(':scope > .config-section-head > button[aria-expanded]').click();
    const samples = section.locator('#config-confirmation-bid_samples');
    await check(samples).toBeEnabled();
    await expect(samples).toHaveAttribute('type', 'number');
    await expect(samples).toHaveAttribute('min', '2');
    await expect(samples).toHaveAttribute('max', '100000');
    await expect(samples).toHaveAttribute('step', '1');
    await samples.fill('193');
    await expect(editor.getByRole('button', {name: 'حفظ كمسودة', exact: true})).toBeEnabled();
    const raw = editor.locator('.raw-json-fallback');
    await raw.locator('summary').click();
    await expect(raw.locator('textarea')).toBeEditable();
    await expect(picker).toHaveValue(seed.revisionId);
    expect(schemaReads).toBe(2);
  });
}
