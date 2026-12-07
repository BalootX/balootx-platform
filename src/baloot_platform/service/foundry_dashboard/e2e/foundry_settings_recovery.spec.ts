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
    // Leave the starting family's schema pending until the editor changes family.
    await page.route(`**${defaultSchemaPath}`, () => {});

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
      await retry.focus();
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
    await expect(alert).toHaveCount(0);
    await expect(retry).toHaveCount(0);
    if (!mobile) await expect(settings.getByRole('complementary', {name: 'كل الإعدادات'})).toBeFocused();
    await expect(notice.getByText(otherNotice, {exact: true})).toBeVisible();
    const pendingSchema = await defaultSchema;
    const canceledSchema = page.waitForEvent('requestfailed', (request) => request === pendingSchema);
    await selectChallenge(page);
    await expect(editor.locator('.config-header h2')).toContainText('التحديات');
    await expect(editor.getByRole('combobox', {name: 'نسخة الملف', exact: true})).toBeEnabled();
    await expect(page.getByPlaceholder('أدخل مفتاح الإدارة وقت الحفظ')).toBeEnabled();
    expect((await canceledSchema).failure()?.errorText).toBe('net::ERR_ABORTED');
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
