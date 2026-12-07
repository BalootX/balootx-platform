import {expect, test, type Locator, type Page, type TestInfo} from '@playwright/test';

const registry = '/api/v1/configuration-registry';
const profiles = '/api/v2/configuration/profiles';
const savedValue = '0.57';
const unsavedValue = '0.79';

async function seedPerformanceDraft(page: Page, testInfo: TestInfo, caseNumber = 0) {
  const active = await page.request.get(`${registry}/resolve`);
  expect(active.ok()).toBe(true);
  const {performance: payload} = (await active.json()).profiles;
  const seed = {family: 'performance', scope: 'room', scopeKey: `unsaved-settings-${testInfo.project.name}-${caseNumber}`};
  payload.profile.version = `99.7.${caseNumber * 2 + (testInfo.project.name === 'mobile-touch-chrome' ? 2 : 1)}`;
  const sourceResponse = await page.request.post(profiles, {data: {...seed, payload, publish: true}});
  expect(sourceResponse.status()).toBe(201);
  const {revisionId: publishedId} = await sourceResponse.json();
  payload.profile.status = 'draft';
  payload.budgets.legal_moves_p95_ms = Number(savedValue);
  const draftResponse = await page.request.post(profiles, {data: {...seed, payload, publish: false}});
  expect(draftResponse.status()).toBe(201);
  const {revisionId: draftId} = await draftResponse.json();
  return {publishedId: publishedId as string, draftId: draftId as string};
}

for (const mobile of [false, true]) {
  test(`Settings protects unsaved draft edits ${mobile ? '@mobile' : 'desktop'}`, async ({page}, testInfo) => {
    const {draftId} = await seedPerformanceDraft(page, testInfo);

    await page.goto('/configuration-studio');
    await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
    await expect(page.locator('html')).toHaveAttribute('lang', /^ar/);

    const families = page.locator('.family-select select');
    const revisions = page.locator('.revision-picker select');
    const field = page.locator('#config-budgets-legal_moves_p95_ms');
    const save = page.getByRole('button', {name: 'حفظ كمسودة', exact: true});
    const overview = page.locator('.workspace-nav').getByRole('button', {name: /نظرة عامة/});
    const settings = page.locator('.workspace-nav').getByRole('button', {name: /الإعدادات والقواعد/});
    const dialog = page.getByRole('alertdialog', {name: 'تغييرات غير محفوظة'});
    const stay = dialog.getByRole('button', {name: 'البقاء في المحرر', exact: true});
    const discard = dialog.getByRole('button', {name: 'تجاهل التغييرات', exact: true});
    const activate = (control: Locator) => mobile ? control.tap() : control.press('Enter');
    const familyControl = async (family: string) => {
      const option = families.locator(`option[value="${family}"]`);
      await expect(option).toBeAttached();
      const label = (await option.innerText()).trim();
      return mobile ? families : page.locator('.family-nav').getByRole('button', {name: new RegExp(label)});
    };
    const chooseFamily = async (family: string, control: Locator) => {
      if (mobile) await control.selectOption(family);
      else await activate(control);
    };
    const reopenDraft = async () => {
      await chooseFamily('performance', await familyControl('performance'));
      await expect(revisions.locator(`option[value="${draftId}"]`)).toBeAttached();
      await revisions.selectOption(draftId);
      await expect(revisions).toHaveValue(draftId);
      await expect(field).toHaveValue(savedValue);
      await expect(save).toBeDisabled();
      await expect(dialog).toHaveCount(0);
    };
    const edit = async () => {
      await field.fill(unsavedValue);
      await expect(save).toBeEnabled();
    };
    const choosePublished = async () => {
      // The oldest revision is published even if other hosted tests seed drafts.
      const id = await revisions.locator('option').last().getAttribute('value');
      if (mobile) await revisions.selectOption(id!);
      else await revisions.press('End');
      return id!;
    };
    const expectPrompt = async () => {
      await expect(dialog).toBeVisible({timeout: 5_000});
      await expect(dialog).toHaveAccessibleDescription('إذا غادرت الآن، بتفقد التغييرات من آخر حفظ.');
      await expect(stay).toBeFocused();
    };
    const expectStayed = async (trigger: Locator) => {
      await expect(dialog).toHaveCount(0);
      await expect(trigger).toBeFocused();
      await expect(revisions).toHaveValue(draftId);
      await expect(field).toHaveValue(unsavedValue);
      await expect(save).toBeEnabled();
      await expect(page).toHaveURL(/\/foundry\?section=settings$/);
    };

    await reopenDraft();
    await edit();
    await choosePublished();
    await expectPrompt();
    expect(await dialog.evaluate(element => element.matches(':modal') && getComputedStyle(element).direction === 'rtl')).toBe(true);
    await expect.poll(() => dialog.evaluate(element => {
      const box = element.getBoundingClientRect();
      return box.top >= 0 && box.bottom <= window.innerHeight && box.left >= 0 && box.right <= window.innerWidth;
    })).toBe(true);
    const targets = await dialog.getByRole('button').evaluateAll(buttons => buttons.map(button => {
      const {x, y, width, height} = button.getBoundingClientRect();
      const hit = document.elementFromPoint(x + width / 2, y + height / 2);
      return {width, height, hit: button.contains(hit)};
    }));
    for (const target of targets) {
      expect(target.width).toBeGreaterThanOrEqual(44);
      expect(target.height).toBeGreaterThanOrEqual(44);
      expect(target.hit).toBe(true);
    }
    await testInfo.attach('unsaved-settings-confirmation', {body: await page.screenshot(), contentType: 'image/png'});
    await activate(stay);
    await expectStayed(revisions);
    await choosePublished();
    await expectPrompt();
    await page.keyboard.press('Escape');
    await expectStayed(revisions);
    const published = await choosePublished();
    await expectPrompt();
    if (!mobile) {
      await page.keyboard.press('Tab');
      await expect(discard).toBeFocused();
    }
    await activate(discard);
    await expect(revisions).toHaveValue(published);
    await reopenDraft();

    await edit();
    const rules = await familyControl('rules');
    await chooseFamily('rules', rules);
    await expectPrompt();
    await activate(stay);
    await expectStayed(rules);
    await chooseFamily('rules', rules);
    await expectPrompt();
    await activate(discard);
    await expect(families).toHaveValue('rules');
    await reopenDraft();

    await edit();
    const patchUrl = `${profiles}/${draftId}`;
    const saveResponse = () => page.waitForResponse(response =>
      new URL(response.url()).pathname === patchUrl && response.request().method() === 'PATCH');
    await page.route(`**${patchUrl}`, async route => {
      const headers = await route.request().allHeaders();
      delete headers['x-api-key'];
      await route.continue({headers});
    }, {times: 1});
    const refused = saveResponse();
    await activate(save);
    expect([401, 403]).toContain((await refused).status());
    await expect(save).toBeEnabled();
    await activate(overview);
    await expectPrompt();
    await activate(stay);
    await expectStayed(overview);
    await activate(overview);
    await expectPrompt();
    await activate(discard);
    await expect(page).toHaveURL(/\/foundry$/);
    await activate(settings);
    await reopenDraft();

    await edit();
    const saved = saveResponse();
    await activate(save);
    expect((await saved).status()).toBe(200);
    await expect(page.getByRole('button', {name: 'افحص المسودة', exact: true})).toBeEnabled();
    const publishedUrl = `**${registry}/profiles/${published}`;
    let releaseRead!: () => void;
    const readPending = new Promise<void>(resolve => { releaseRead = resolve; });
    await page.route(publishedUrl, async route => {
      await readPending;
      await route.continue();
    }, {times: 1});
    try {
      await choosePublished();
      await expect(field).toBeDisabled();
      await expect(revisions).toHaveValue(draftId);
      await expect(dialog).toHaveCount(0);
    } finally {
      releaseRead();
    }
    await expect(revisions).toHaveValue(published);
    await expect(dialog).toHaveCount(0);
    await revisions.selectOption(draftId);
    await expect(field).toHaveValue(unsavedValue);
    await expect(save).toBeDisabled();
  });
}

async function openDraft(page: Page, testInfo: TestInfo, caseNumber: number) {
  const ids = await seedPerformanceDraft(page, testInfo, caseNumber);
  await page.goto('/configuration-studio');
  const families = page.locator('.family-select select');
  const performance = families.locator('option[value="performance"]');
  await expect(performance).toBeAttached();
  const mobile = testInfo.project.name === 'mobile-touch-chrome';
  const activate = (control: Locator) => mobile ? control.tap() : control.press('Enter');
  if (mobile) await families.selectOption('performance');
  else await activate(page.locator('.family-nav').getByRole('button', {name: new RegExp((await performance.innerText()).trim())}));
  const revisions = page.locator('.revision-picker select');
  await revisions.selectOption(ids.draftId);
  const field = page.locator('#config-budgets-legal_moves_p95_ms');
  await expect(field).toBeEnabled();
  await expect(field).toHaveValue(savedValue);
  const alert = page.getByRole('alertdialog', {name: 'تغييرات غير محفوظة'});
  return {
    ...ids, revisions, field, activate, alert,
    save: page.getByRole('button', {name: 'حفظ كمسودة', exact: true}),
    stay: alert.getByRole('button', {name: 'البقاء في المحرر', exact: true}),
    discard: alert.getByRole('button', {name: 'تجاهل التغييرات', exact: true}),
    overview: page.locator('.workspace-nav').getByRole('button', {name: /نظرة عامة/}),
    raw: page.locator('.raw-json-fallback textarea'),
    openRaw: () => activate(page.locator('.raw-json-fallback summary')),
    compare: page.getByRole('button', {name: 'عرض الفروقات', exact: true}),
  };
}

async function holdReply(page: Page, path: string, method = 'GET') {
  let seen!: () => void;
  let release!: () => void;
  const requested = new Promise<void>(resolve => { seen = resolve; });
  const held = new Promise<void>(resolve => { release = resolve; });
  const match = (url: URL) => url.pathname === path;
  await page.route(match, async route => {
    seen();
    await held;
    await route.continue();
  }, {times: 1});
  return {
    requested, release,
    async finish() {
      const reply = page.waitForResponse(response => match(new URL(response.url())) && response.request().method() === method);
      release();
      const response = await reply;
      expect(response.ok()).toBe(true);
      await response.finished();
      // Let the served client consume the completed response and paint its state.
      await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
    },
  };
}

for (const mode of ['desktop', '@mobile']) {
  test(`Settings protects typed and JSON inputs during save and refresh ${mode}`, async ({page}, testInfo) => {
    const editor = await openDraft(page, testInfo, 1);
    const {activate, draftId, publishedId, field, raw, save, revisions, discard} = editor;
    await editor.openRaw();
    await field.fill(unsavedValue);
    const appliedText = await raw.inputValue();
    const unappliedText = appliedText + '\n  invalid';
    await raw.fill(unappliedText);
    const patchPath = `${profiles}/${draftId}`;
    const patch = await holdReply(page, patchPath, 'PATCH');
    const refresh = await holdReply(page, `${registry}/profiles/${draftId}`);
    try {
      await activate(save);
      await patch.requested;
      await expect(field).toBeDisabled({timeout: 5_000});
      await expect(raw).toBeDisabled();
      await expect(page.locator('.config-actions [role="status"]')).toContainText('جاري حفظ المسودة');
      await patch.finish();
      await refresh.requested;
      await expect(field).toBeDisabled();
      await expect(raw).toBeDisabled();
      await refresh.finish();
    } finally {
      patch.release();
      refresh.release();
    }
    await expect(field).toBeEnabled();
    await expect(raw).toBeEnabled();
    await expect(field).toHaveValue(unsavedValue);
    await expect(raw).toHaveValue(unappliedText);
    await raw.fill(appliedText);
    await field.fill('0.81');
    const stale = await holdReply(page, patchPath, 'PATCH');
    try {
      await activate(save);
      await stale.requested;
      await revisions.selectOption(publishedId);
      await activate(discard);
      await expect(revisions).toHaveValue(publishedId);
      await stale.finish();
      await expect(revisions).toHaveValue(publishedId);
    } finally {
      stale.release();
    }
    await revisions.selectOption(draftId);
    await expect(field).toHaveValue('0.81');
  });

  test(`Settings keeps later navigation decisions on the visible revision ${mode}`, async ({page}, testInfo) => {
    const {activate, revisions, draftId, publishedId, field, discard, alert, stay, overview} = await openDraft(page, testInfo, 2);
    const publishedPath = `${registry}/profiles/${publishedId}`;
    await field.fill(unsavedValue);
    for (const escape of [false, true]) {
      const held = await holdReply(page, publishedPath);
      try {
        await revisions.selectOption(publishedId);
        await activate(discard);
        await held.requested;
        await activate(overview);
        await expect(stay).toBeFocused();
        if (escape) await page.keyboard.press('Escape');
        else await activate(stay);
        await expect(alert).toHaveCount(0);
        await expect(overview).toBeFocused();
        await expect(field).toBeEnabled({timeout: 5_000});
        await held.finish();
        await expect(revisions).toHaveValue(draftId);
        await expect(field).toHaveValue(unsavedValue);
      } finally {
        held.release();
      }
    }
    await page.route(url => url.pathname === publishedPath, route => route.fulfill({
      status: 503, json: {detail: 'Synthetic revision unavailable'},
    }), {times: 1});
    await revisions.selectOption(publishedId);
    await activate(discard);
    await expect(page.locator('.notice-region')).toContainText('Synthetic revision unavailable');
    await expect(revisions).toHaveValue(draftId);
    await expect(field).toBeEnabled();
    await expect(field).toHaveValue(unsavedValue);
  });

  test(`Settings protects unapplied JSON including invalid text ${mode}`, async ({page}, testInfo) => {
    const editor = await openDraft(page, testInfo, 3);
    const {activate, revisions, draftId, publishedId, field, discard, alert, stay, overview, raw, save} = editor;
    await editor.openRaw();
    const original = await raw.inputValue();
    const invalid = original.slice(0, -1) + '\n  invalid';
    const apply = page.getByRole('button', {name: 'طبّق JSON الصحيح', exact: true});
    await raw.fill(invalid);
    await expect(raw).toHaveAttribute('aria-invalid', 'true');
    await expect(apply).toBeDisabled();
    await expect(save).toBeDisabled();
    await revisions.selectOption(publishedId);
    await expect(stay).toBeFocused({timeout: 5_000});
    await activate(stay);
    await expect(revisions).toBeFocused();
    await expect(revisions).toHaveValue(draftId);
    await expect(raw).toHaveValue(invalid);
    await activate(overview);
    await expect(stay).toBeFocused();
    await page.keyboard.press('Escape');
    await expect(overview).toBeFocused();
    await expect(raw).toHaveValue(invalid);

    await raw.fill(original);
    await revisions.selectOption(publishedId);
    await expect(revisions).toHaveValue(publishedId);
    await expect(alert).toHaveCount(0);
    await revisions.selectOption(draftId);
    await expect(raw).toHaveValue(original);
    await raw.fill(invalid);
    await revisions.selectOption(publishedId);
    await activate(discard);
    await expect(revisions).toHaveValue(publishedId);
    await revisions.selectOption(draftId);
    await expect(raw).toHaveValue(original);
    const valid = JSON.parse(original);
    valid.budgets.legal_moves_p95_ms = Number(unsavedValue);
    await raw.fill(JSON.stringify(valid, null, 2));
    await activate(apply);
    await expect(field).toHaveValue(unsavedValue);
    await expect(save).toBeEnabled();
    await raw.fill(invalid);
    await activate(overview);
    await activate(discard);
    await expect(page).toHaveURL(/\/foundry$/);
  });

  test(`Settings navigation confirmation outranks a delayed comparison ${mode}`, async ({page}, testInfo) => {
    const {activate, compare, field, alert, stay, overview} = await openDraft(page, testInfo, 4);
    const held = await holdReply(page, `${registry}/profiles:compare`);
    const drawer = page.getByRole('dialog', {name: 'مقارنة نسختين'});
    try {
      await field.fill(unsavedValue);
      await activate(compare);
      await held.requested;
      await activate(overview);
      await expect(stay).toBeFocused();
      await held.finish();
      await expect(stay).toBeFocused({timeout: 5_000});
      await expect(drawer).toHaveCount(0);
      await page.keyboard.press('Escape');
      await expect(alert).toHaveCount(0);
      await expect(overview).toBeFocused();
      await expect(field).toHaveValue(unsavedValue);
    } finally {
      held.release();
    }
    await activate(compare);
    await expect(drawer).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(drawer).toHaveCount(0);
    await expect(compare).toBeFocused();
  });
}
