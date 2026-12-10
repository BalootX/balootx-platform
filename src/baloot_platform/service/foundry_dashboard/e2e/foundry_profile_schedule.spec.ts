import {expect, type APIResponse, type Page} from '@playwright/test';
import {test} from './openapiFixtures';

const registry = '/api/v1/configuration-registry';
const createPath = '/api/v2/configuration/profiles';
const wallTime = '2027-01-15T09:15';
const zone = 'Asia/Riyadh';
const family = 'performance';

test.use({timezoneId: 'UTC'});

async function readJson(response: Pick<APIResponse, 'status' | 'json'>, status = 200) {
  expect(response.status()).toBe(status);
  return response.json();
}

async function openSettings(page: Page) {
  const response = await page.goto('/configuration-studio');
  expect(new URL(response!.request().redirectedFrom()!.url()).pathname).toBe('/configuration-studio');
  await expect(page).toHaveURL(/\/foundry\?section=settings$/);
  await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
  await expect(page.locator('html')).toHaveAttribute('lang', /^ar/);
  expect(await page.evaluate(() => Intl.DateTimeFormat().resolvedOptions().timeZone)).toBe('UTC');
  await selectPerformanceFamily(page);
}

async function selectPerformanceFamily(page: Page) {
  const picker = page.locator('.family-select select');
  const option = picker.locator('option[value="performance"]');
  await expect(option).toHaveCount(1);
  if (await picker.isVisible()) await picker.selectOption(family);
  else {
    const name = (await option.textContent())!.trim();
    await page.locator('.family-nav').getByRole('button', {name}).click();
  }
  await expect(page.locator('.revision-picker select')).toBeVisible();
}

for (const project of ['desktop', '@mobile']) {
  test('served Settings schedules, rejects, validates and reloads a draft ' + project, async ({page}, testInfo) => {
    const active = await readJson(await page.request.get(registry + '/resolve'));
    const sourcePayload = active.profiles[family];
    const dimensions = {scope: 'room', tenantId: 'fixture-tenant-' + testInfo.project.name, environment: 'fixture-settings'};
    const scopes = ['scheduled', 'cleared', 'plain', 'existing-published', 'wildcard-scheduled'];
    const sources = [];
    for (const [index, name] of scopes.entries()) {
      const payload = structuredClone(sourcePayload);
      payload.profile.version = '99.' + (project === '@mobile' ? 2 : 1) + '.' + (index + 1);
      const scopeKey = name === 'plain' || name === 'wildcard-scheduled'
        ? '*'
        : 'foundry-schedule-' + testInfo.project.name + '-' + name;
      const response = await page.request.post(createPath, {data: {
        family, payload, ...dimensions, scopeKey, publish: true,
        ...(name === 'scheduled' ? {localSchedule: {effectiveUntil: '2099-01-01T09:15', timeZone: zone}} : {}),
      }});
      sources.push(await readJson(response, 201));
    }
    const matchingSource = sources[3];
    const matchingPayload = structuredClone(matchingSource.payload);
    matchingPayload.profile.status = 'draft';
    const matchingSchedule = {effectiveFrom: wallTime, effectiveUntil: '2027-01-15T10:15', timeZone: zone};
    const publishedMatch = await readJson(await page.request.post(createPath, {data: {
      family, payload: matchingPayload, ...dimensions, scopeKey: matchingSource.scopeKey,
      publish: true, localSchedule: matchingSchedule,
    }}), 201);
    expect(publishedMatch.status).toBe('published');
    expect(publishedMatch.revisionId).not.toBe(matchingSource.revisionId);

    if (project === '@mobile') await page.setViewportSize({width: 320, height: 844});
    await openSettings(page);
    const revisions = page.locator('.revision-picker select');
    const form = page.locator('.profile-schedule-form');
    const disclosure = form.locator('details');
    const summary = disclosure.locator('summary');
    const start = form.getByLabel('يبدأ السريان', {exact: true});
    const end = form.getByLabel('ينتهي السريان', {exact: true});
    const timeZone = form.getByLabel('المنطقة الزمنية', {exact: true});
    const create = form.getByRole('button', {name: 'سوّ مسودة جديدة', exact: true});
    const saved = page.locator('.profile-schedule-saved');
    const status = page.locator('.notice-region');
    const createCount = {value: 0};
    const isCreate = (url: string, method: string) => new URL(url).pathname === createPath && method === 'POST';
    page.on('request', request => { if (isCreate(request.url(), request.method())) createCount.value++; });
    const waitForCreate = () => page.waitForResponse(response => isCreate(response.url(), response.request().method()));
    const submit = async () => {
      const response = waitForCreate();
      await create.click();
      return response;
    };
    const selectSource = async (revisionId: string) => {
      await revisions.selectOption(revisionId);
      await expect(revisions).toHaveValue(revisionId);
      await expect(disclosure).toHaveJSProperty('open', false);
      await expect(create).toBeEnabled();
    };

    await selectSource(sources[0].revisionId);
    await expect(saved).toContainText('2099-01-01T09:15');
    await expect(summary).toHaveText('جدولة السريان (اختياري)');
    await summary.focus();
    await expect(summary).toBeFocused();
    await summary.press('Enter');
    await summary.press('Tab');
    await expect(start).toBeFocused();
    for (const field of [start, end, timeZone]) await expect(field).toHaveValue('');
    await expect(timeZone).toHaveAccessibleDescription(/Asia\/Riyadh/);
    const layout = await form.evaluate(element => {
      const bounds = [...element.querySelectorAll('input')].map(input => input.getBoundingClientRect());
      return {
        withinViewport: bounds.every(rect => rect.left >= 0 && rect.right <= document.documentElement.clientWidth),
        stacked: bounds.every((rect, index) => index === 0 || rect.top >= bounds[index - 1].bottom),
        reflow: document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1,
      };
    });
    expect(layout.withinViewport && layout.reflow).toBe(true);
    if (project === '@mobile') expect(layout.stacked).toBe(true);

    await start.fill(wallTime);
    await create.click();
    await expect(timeZone).toBeFocused();
    await expect(timeZone).toHaveAttribute('aria-invalid', 'true');
    expect(createCount.value).toBe(0);
    await timeZone.fill('Invalid/Zone');
    expect((await submit()).status()).toBe(422);
    await expect(timeZone).toBeFocused();
    await expect(timeZone).toHaveAccessibleDescription(/أدخل منطقة زمنية صحيحة/);
    await expect(timeZone).toHaveValue('Invalid/Zone');
    await expect(start).toHaveValue(wallTime);

    await timeZone.fill('America/New_York');
    await start.fill('2027-03-14T02:30');
    expect((await submit()).status()).toBe(422);
    await expect(start).toBeFocused();
    await expect(start).toHaveAccessibleDescription(/اختر وقتًا محليًا موجودًا وغير مكرر/);
    await expect(start).toHaveValue('2027-03-14T02:30');
    await expect(timeZone).toHaveValue('America/New_York');
    await expect.poll(() => start.evaluate(input => {
      const {left, top, width, height} = input.getBoundingClientRect();
      return document.elementFromPoint(left + width / 2, top + height / 2) === input;
    })).toBe(true);
    await page.screenshot({path: testInfo.outputPath('audit-profile-schedule-refused.png')});

    await start.fill(wallTime);
    await end.fill('2027-11-07T01:30');
    expect((await submit()).status()).toBe(422);
    await expect(end).toBeFocused();
    await expect(end).toHaveAccessibleDescription(/غير مكرر/);
    await expect(end).toHaveValue('2027-11-07T01:30');
    await timeZone.fill(zone);
    await end.fill('2027-01-15T09:14');
    expect((await submit()).status()).toBe(422);
    await expect(end).toBeFocused();
    await expect(end).toHaveAccessibleDescription(/خلّ وقت النهاية بعد وقت البداية/);
    await end.fill('');

    const snapshot = async (scopeKey: string) => {
      const params = {family, scope: dimensions.scope, scopeKey};
      const {items} = await readJson(await page.request.get(registry + '/profiles', {params}));
      const audit = await Promise.all(items.map(async (item: {revisionId: string}) =>
        readJson(await page.request.get(registry + '/profiles/' + item.revisionId + '/events'))));
      return {items, audit};
    };
    const before = await snapshot(sources[0].scopeKey);
    expect(before.items.map((item: {revisionId: string}) => item.revisionId)).toEqual([sources[0].revisionId]);
    expect(before.audit[0].verification.valid).toBe(true);
    const createUrl = '**' + createPath;
    await page.route(createUrl, async route => {
      const headers = await route.request().allHeaders();
      delete headers['x-api-key'];
      await route.continue({headers});
    }, {times: 1});
    const denial = await submit();
    expect([401, 403]).toContain(denial.status());
    const error = form.locator('[data-profile-create-error]');
    await expect(error).toBeFocused();
    await expect(error).toContainText('مفتاح الإدارة');
    await expect(timeZone).toHaveValue(zone);
    await expect(start).toHaveValue(wallTime);
    expect(await snapshot(sources[0].scopeKey)).toEqual(before);

    let resumeRequest!: () => void;
    const pending = new Promise<void>(resolve => { resumeRequest = resolve; });
    await page.route(createUrl, async route => {
      await pending;
      await route.continue();
    }, {times: 1});
    const observed = page.waitForRequest(request => isCreate(request.url(), request.method()));
    const created = waitForCreate();
    const beforeCreate = createCount.value;
    try {
      await create.click();
      await observed;
      await expect(status).toContainText('جاري إنشاء المسودة');
      await expect(create).toBeDisabled();
      await form.evaluate((element: HTMLFormElement) => element.requestSubmit());
    } finally {
      resumeRequest();
    }
    const createResponse = await created;
    const requestBody = createResponse.request().postDataJSON();
    expect(requestBody).toMatchObject({...dimensions, scopeKey: sources[0].scopeKey, publish: false});
    expect(requestBody.localSchedule).toEqual({effectiveFrom: wallTime, timeZone: zone});
    const draft = await readJson(createResponse, 201);
    expect(draft).toMatchObject({
      ...dimensions, scopeKey: sources[0].scopeKey,
      status: 'draft', effectiveFrom: '2027-01-15T06:15:00+00:00', effectiveUntil: null,
      localSchedule: {effectiveFrom: wallTime + ':00', timeZone: zone},
    });
    expect(draft.localSchedule.zoneDataVersion).toBeTruthy();
    expect(createCount.value).toBe(beforeCreate + 1);
    await expect(revisions).toHaveValue(draft.revisionId);
    await expect(status).toContainText('انحفظت المسودة بجدول سريان');
    await expect(saved).toContainText(wallTime);
    await expect(saved).toContainText(zone);
    await expect(saved.locator('input')).toHaveCount(0);

    const validation = page.waitForResponse(response => response.url().endsWith('/' + draft.revisionId + ':validate'));
    await page.getByRole('button', {name: 'افحص المسودة', exact: true}).click();
    expect(await readJson(await validation)).toMatchObject({valid: true, revisionId: draft.revisionId, automaticProductionApply: false});
    await expect(page.locator('.draft-proof-flow .status')).toHaveText('المسودة سليمة');
    const history = await readJson(await page.request.get(registry + '/profiles/' + draft.revisionId + '/events'));
    expect(history.verification.valid).toBe(true);
    expect(history.items.map((item: {eventType: string}) => item.eventType)).toEqual(['created']);

    await page.reload();
    await selectPerformanceFamily(page);
    await revisions.selectOption(draft.revisionId);
    await expect(revisions).toHaveValue(draft.revisionId);
    await expect(saved).toContainText(wallTime);
    await expect(saved).toContainText(zone);
    await saved.scrollIntoViewIfNeeded();
    await page.screenshot({path: testInfo.outputPath('audit-profile-schedule-saved.png')});
    const persisted = await readJson(await page.request.get(registry + '/profiles/' + draft.revisionId));
    expect(persisted).toMatchObject({...dimensions, scopeKey: sources[0].scopeKey, status: 'draft'});
    expect(persisted.localSchedule).toEqual(draft.localSchedule);
    expect(persisted.effectiveFrom).toBe(draft.effectiveFrom);

    await selectSource(sources[0].revisionId);
    const conflict = await submit();
    expect(conflict.status()).toBe(409);
    await expect(error).toBeFocused();
    await expect(error).toContainText('تعذّر إنشاء المسودة');

    await selectSource(sources[1].revisionId);
    if (project === '@mobile') await summary.tap();
    else await summary.click();
    await start.fill(wallTime);
    await end.fill('2027-01-15T09:16');
    await timeZone.fill(zone);
    await start.fill('');
    await end.fill('');
    const cleared = await submit();
    expect(cleared.request().postDataJSON()).toMatchObject({...dimensions, scopeKey: sources[1].scopeKey, publish: false});
    expect(cleared.request().postDataJSON()).not.toHaveProperty('localSchedule');
    const clearedDraft = await readJson(cleared, 201);
    expect(clearedDraft).toMatchObject({...dimensions, scopeKey: sources[1].scopeKey, status: 'draft'});
    expect(clearedDraft).not.toHaveProperty('localSchedule');

    await selectSource(sources[2].revisionId);
    const plain = await submit();
    expect(plain.request().postDataJSON()).toMatchObject({...dimensions, scopeKey: '*', publish: false});
    expect(plain.request().postDataJSON()).not.toHaveProperty('localSchedule');
    const plainDraft = await readJson(plain, 201);
    expect(plainDraft).toMatchObject({...dimensions, scopeKey: '*', status: 'draft'});
    expect(plainDraft).not.toHaveProperty('localSchedule');

    await selectSource(matchingSource.revisionId);
    await summary.click();
    await start.fill(matchingSchedule.effectiveFrom);
    await end.fill(matchingSchedule.effectiveUntil);
    await timeZone.fill(zone);
    const beforeMatch = await snapshot(matchingSource.scopeKey);
    const existing = await submit();
    expect(existing.request().postDataJSON()).toMatchObject({
      ...dimensions, scopeKey: matchingSource.scopeKey, publish: false, localSchedule: matchingSchedule,
    });
    expect(await readJson(existing, 201)).toMatchObject({revisionId: publishedMatch.revisionId, status: 'published'});
    await expect(error).toBeFocused();
    await expect(error).toContainText('تعذّر إنشاء المسودة لأن نسخة مطابقة موجودة بالفعل');
    await expect(status).not.toContainText('انحفظت المسودة');
    await expect(revisions).toHaveValue(matchingSource.revisionId);
    await expect(start).toHaveValue(matchingSchedule.effectiveFrom);
    await expect(end).toHaveValue(matchingSchedule.effectiveUntil);
    await expect(timeZone).toHaveValue(zone);
    await expect(create).toBeEnabled();
    expect(await snapshot(matchingSource.scopeKey)).toEqual(beforeMatch);
    await page.screenshot({path: testInfo.outputPath('audit-profile-schedule-existing-published.png')});

    await selectSource(sources[4].revisionId);
    await summary.click();
    await start.fill(wallTime);
    await timeZone.fill(zone);
    const wildcard = await submit();
    expect(wildcard.request().postDataJSON()).toMatchObject({
      ...dimensions, scopeKey: '*', publish: false, localSchedule: {effectiveFrom: wallTime, timeZone: zone},
    });
    const wildcardDraft = await readJson(wildcard, 201);
    expect(wildcardDraft).toMatchObject({
      ...dimensions, scopeKey: '*', status: 'draft', localSchedule: {effectiveFrom: wallTime + ':00', timeZone: zone},
    });
    await expect(revisions).toHaveValue(wildcardDraft.revisionId);

    const stillActive = await readJson(await page.request.get(registry + '/resolve'));
    expect(stillActive.bundle.revisionId).toBe(active.bundle.revisionId);
    expect(stillActive.profileRevisions[family].revisionId).toBe(active.profileRevisions[family].revisionId);
  });
}
