import {expect, test, type Locator, type Page, type Route, type TestInfo} from '@playwright/test';

const registry = '/api/v1/configuration-registry';
const profiles = '/api/v2/configuration/profiles';
const savedValue = '0.57';
const unsavedValue = '0.79';

async function seedPerformanceDraft(page: Page, testInfo: TestInfo, caseNumber = 0, seedPublished = true) {
  const active = await page.request.get(`${registry}/resolve`);
  expect(active.ok()).toBe(true);
  const {profiles: {performance: payload}, profileRevisions} = await active.json();
  const seed = {family: 'performance', scope: 'room', scopeKey: `unsaved-settings-${testInfo.project.name}-${caseNumber}`};
  payload.profile.version = `99.7.${caseNumber * 2 + (testInfo.project.name === 'mobile-touch-chrome' ? 2 : 1)}`;
  let publishedId = profileRevisions.performance.revisionId as string;
  if (seedPublished) {
    const sourceResponse = await page.request.post(profiles, {data: {...seed, payload, publish: true}});
    expect(sourceResponse.status()).toBe(201);
    publishedId = (await sourceResponse.json()).revisionId;
  }
  payload.profile.status = 'draft';
  payload.budgets.legal_moves_p95_ms = Number(savedValue);
  const draftResponse = await page.request.post(profiles, {data: {...seed, payload, publish: false}});
  expect(draftResponse.status()).toBe(201);
  const {revisionId: draftId} = await draftResponse.json();
  return {publishedId, draftId: draftId as string};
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

async function openDraft(page: Page, testInfo: TestInfo, caseNumber: number, seedPublished = true) {
  const ids = await seedPerformanceDraft(page, testInfo, caseNumber, seedPublished);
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

async function holdReply(page: Page, path: string, method = 'GET', mock?: {status: number; json: unknown}) {
  let seen!: () => void;
  let release!: () => void;
  const requested = new Promise<void>(resolve => { seen = resolve; });
  const held = new Promise<void>(resolve => { release = resolve; });
  const match = (url: URL) => url.pathname === path;
  let used = false;
  // Keep the interception installed so Chromium leaves other held requests paused.
  await page.route(match, async route => {
    if (used || route.request().method() !== method) return route.fallback();
    used = true;
    seen();
    await held;
    if (mock) await route.fulfill(mock);
    else await route.continue();
  });
  return {
    requested, release,
    async finish() {
      const reply = page.waitForResponse(response => match(new URL(response.url())) && response.request().method() === method);
      release();
      const response = await reply;
      if (mock) expect(response.status()).toBe(mock.status);
      else expect(response.ok()).toBe(true);
      await response.finished();
      // Let the served client consume the completed response and paint its state.
      await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
      return response;
    },
  };
}

for (const mode of ['desktop', '@mobile']) {
  for (const fails of [false, true]) {
    test(`Settings keeps a comparison ${fails ? 'failure' : 'result'} on its source revision when cloning ${mode}`, async ({page}, testInfo) => {
      const {activate, publishedId, revisions, field, compare} = await openDraft(page, testInfo, fails ? 13 : 12);
      await revisions.selectOption(publishedId);
      await expect(revisions).toHaveValue(publishedId);
      const clone = await holdReply(page, profiles, 'POST');
      const failure = 'Synthetic comparison of the source revision failed';
      const outgoing = await holdReply(page, `${registry}/profiles:compare`, 'GET', fails ? {status:503, json:{detail:failure}} : undefined);
      const drawer = page.getByRole('dialog', {name: 'مقارنة نسختين'});
      try {
        await activate(page.getByRole('button', {name:'سوّ مسودة جديدة', exact:true}));
        await clone.requested;
        await activate(compare);
        await outgoing.requested;
        const created = await (await clone.finish()).json();
        expect(created.revisionId).not.toBe(publishedId);
        await expect(revisions).toHaveValue(created.revisionId);
        await expect(field).toBeEnabled();
        await outgoing.finish();
        await expect(drawer).toHaveCount(0, {timeout: 5_000});
        await expect(page.getByText(failure, {exact:true})).toHaveCount(0, {timeout: 5_000});
        await expect(page.locator('.notice-region')).toContainText('جهزنا مسودة جديدة مستقلة');
      } finally {
        clone.release();
        outgoing.release();
      }
      await activate(compare);
      await expect(drawer).toBeVisible();
      await page.keyboard.press('Escape');
      await expect(drawer).toHaveCount(0);
      await expect(compare).toBeFocused();
    });
  }

  test(`Settings clears a displayed comparison error when switching revisions ${mode}`, async ({page}, testInfo) => {
    const {activate, publishedId, revisions, compare} = await openDraft(page, testInfo, 14);
    const failure = 'Synthetic comparison unavailable';
    await page.route(url => url.pathname === `${registry}/profiles:compare`, route => route.fulfill({
      status:503, json:{detail:failure},
    }), {times:1});
    await activate(compare);
    const message = page.getByText(failure, {exact:true});
    await expect(message).toBeVisible();
    await revisions.selectOption(publishedId);
    await expect(revisions).toHaveValue(publishedId);
    await expect(message).toHaveCount(0, {timeout: 5_000});
  });

  for (const saveFirst of [false, true]) {
    test(`Settings requires fresh compilation after editing with ${saveFirst ? 'save' : 'compile'} first ${mode}`, async ({page}, testInfo) => {
      const {activate, draftId, field, save} = await openDraft(page, testInfo, saveFirst ? 16 : 15);
      const {items} = await (await page.request.get(`${registry}/bundles`)).json();
      const base = items.find((item: {status:string; componentRevisions:Record<string,string>}) =>
        item.status === 'published' && item.componentRevisions.performance);
      const preview = page.locator('.config-governance').getByLabel(/^حزمة المعاينة/);
      const validate = page.getByRole('button', {name:'افحص المسودة', exact:true});
      const compile = page.getByRole('button', {name:'جرّب التجميع', exact:true});
      const publish = page.getByRole('button', {name:'نشر النسخة', exact:true});
      const proof = page.locator('.draft-proof-flow');
      await preview.selectOption(base.revisionId);
      await activate(validate);
      await expect(proof.locator('.status')).toHaveText('المسودة سليمة');

      const bundlePath = '/api/v2/configuration/bundles';
      let previewNumber = 0;
      await page.route(url => url.pathname === bundlePath, async route => {
        const body = route.request().postDataJSON();
        expect(body.publish).toBe(false);
        expect(body.componentRevisions.performance).toBe(draftId);
        previewNumber++;
        await route.fulfill({status:201, json:{...base, componentRevisions:body.componentRevisions,
          status:'draft', revisionId:`synthetic-preview-${previewNumber}`, version:`99.20.${previewNumber}`}});
      });
      const old = await holdReply(page, `${bundlePath}/synthetic-preview-1:compile`, 'POST', {status:200, json:{publishable:true}});
      const saveNew = async () => {
        await expect(save).toBeEnabled({timeout: 5_000});
        const saved = page.waitForResponse(response => new URL(response.url()).pathname === `${profiles}/${draftId}` && response.request().method() === 'PATCH');
        await activate(save);
        const response = await saved;
        expect(response.status()).toBe(200);
        expect((await response.json()).payload.budgets.legal_moves_p95_ms).toBe(Number(unsavedValue));
        await expect(field).toBeEnabled();
        await expect(save).toBeDisabled();
      };
      try {
        await activate(compile);
        await old.requested;
        await field.fill(unsavedValue);
        if (saveFirst) await saveNew();
        await old.finish();
        if (!saveFirst) await saveNew();
      } finally {
        old.release();
      }
      const validated = page.waitForResponse(response =>
        new URL(response.url()).pathname === `${profiles}/${draftId}:validate` && response.request().method() === 'POST');
      await expect(validate).toBeEnabled();
      await activate(validate);
      expect((await validated).ok()).toBe(true);
      await expect(validate).toBeEnabled();
      await expect(publish).toBeDisabled();
      await expect(proof.locator('.status')).toHaveText('المسودة سليمة');
      await expect(proof.getByText(/99\.20\.1/)).toHaveCount(0);

      await page.route(url => url.pathname === `${bundlePath}/synthetic-preview-2:compile`,
        route => route.fulfill({status:200, json:{publishable:true}}), {times:1});
      await activate(compile);
      await expect(proof.getByText(/99\.20\.2/)).toBeVisible();
      await expect(proof.locator('.status')).toHaveText('التغطية كاملة');
      await expect(publish).toBeEnabled();
    });
  }
}

async function openDraftProof(page: Page, testInfo: TestInfo, caseNumber: number) {
  const draft = await openDraft(page, testInfo, caseNumber, false);
  const {items} = await (await page.request.get(`${registry}/bundles`)).json();
  const base = items.find((item: {status:string; componentRevisions:Record<string,string>}) =>
    item.status === 'published' && item.componentRevisions.performance);
  const basePicker = page.locator('.config-governance').getByLabel(/^حزمة المعاينة/);
  const validate = page.getByRole('button', {name:'افحص المسودة', exact:true});
  const compile = page.getByRole('button', {name:'جرّب التجميع', exact:true});
  const publish = page.getByRole('button', {name:'نشر النسخة', exact:true});
  const proof = page.locator('.draft-proof-flow');
  await basePicker.selectOption(base.revisionId);
  await draft.activate(validate);
  await expect(proof.locator('.status')).toHaveText('المسودة سليمة');
  await expect(compile).toBeEnabled();
  return {...draft, validate, compile, publish, proof};
}

const bundlesPath = '/api/v2/configuration/bundles';
const compileBundle = (url: URL) => url.pathname.startsWith(`${bundlesPath}/`) && url.pathname.endsWith(':compile');

async function deliverPublishableCompilation(route: Route, beforeReply?: () => Promise<void>) {
  const response = await route.fetch();
  expect(response.ok()).toBe(true);
  await beforeReply?.();
  // Make eligibility observable even when the fixture's domain coverage is incomplete.
  await route.fulfill({response, json:{...await response.json(), publishable:true}});
}

for (const mode of ['desktop', '@mobile']) {
  test(`Settings refuses compilation from a concurrent save ${mode}`, async ({page, request}, testInfo) => {
    const {activate, draftId, publishedId, revisions, field, validate, compile, publish, proof} =
      await openDraftProof(page, testInfo, 17);
    const path = `${profiles}/${draftId}`;
    const initial = await request.get(path);
    expect(initial.ok()).toBe(true);
    const {payload, etag} = await initial.json();
    payload.budgets.legal_moves_p95_ms = Number(unsavedValue);
    const sourceMismatch = 'تغيّرت النسخة أثناء الفحص. افتحها مرة ثانية قبل النشر.';
    const notice = page.getByRole('alert').filter({hasText:sourceMismatch});
    let compilations = 0;
    await page.route(compileBundle, async route => {
      if (++compilations === 1) {
        // Use a separate client to save B after validation of A and before the compiler reads.
        const saved = await request.patch(path, {data:{payload, expectedEtag:etag}});
        expect(saved.status()).toBe(200);
        const {etag: savedEtag, payloadSha256} = await saved.json();
        expect(savedEtag).toBeGreaterThan(etag);
        const bundleRevision = new URL(route.request().url()).pathname.slice(bundlesPath.length + 1, -':compile'.length);
        const resolved = await request.get(`${registry}/bundles/${bundleRevision}:resolve?allowDraft=true`);
        expect(resolved.status()).toBe(200);
        expect((await resolved.json()).profileRevisions.performance.payloadSha256).toBe(payloadSha256);
      }
      await deliverPublishableCompilation(route);
    });
    await activate(compile);
    await expect(validate).toBeEnabled();
    await expect(publish).toBeDisabled({timeout:5_000});
    await expect(compile).toBeDisabled();
    await expect(notice).toBeVisible();
    await expect(proof.getByText(/حزمة المعاينة/)).toHaveCount(0);
    await expect(field).toHaveValue(savedValue);

    // Reopen the version to get B, then produce fresh proof against that ETag.
    await revisions.selectOption(publishedId);
    await expect(revisions).toHaveValue(publishedId);
    await revisions.selectOption(draftId);
    await expect(field).toHaveValue(unsavedValue);
    await activate(validate);
    await expect(compile).toBeEnabled();
    await activate(compile);
    await expect(publish).toBeEnabled();
    await expect(notice).toHaveCount(0);
  });

  test(`Settings blocks Publish with unapplied JSON during compilation ${mode}`, async ({page}, testInfo) => {
    const {activate, openRaw, raw, field, save, validate, compile, publish, proof} =
      await openDraftProof(page, testInfo, 18);
    let publishRequests = 0;
    await page.route(url => url.pathname.endsWith(':publish'), async route => {
      publishRequests++;
      await route.fulfill({status:409, json:{detail:'synthetic publish prevention'}});
    });
    await openRaw();
    const original = await raw.inputValue();
    const invalid = original.slice(0, -1);
    let started!: () => void;
    let complete!: () => void;
    const requested = new Promise<void>(resolve => { started = resolve; });
    const held = new Promise<void>(resolve => { complete = resolve; });
    await page.route(compileBundle, route => deliverPublishableCompilation(route, async () => {
      started();
      await held;
    }));
    try {
      await activate(compile);
      await requested;
      await raw.fill(invalid);
      await expect(raw).toHaveAttribute('aria-invalid', 'true');
    } finally {
      complete();
    }
    await expect(proof.locator('.status')).toHaveText('التغطية كاملة');
    await expect(publish).toBeDisabled({timeout:5_000});
    await expect(compile).toBeDisabled();
    await expect(validate).toBeDisabled();
    await publish.dispatchEvent('click');
    await expect(raw).toHaveValue(invalid);
    const pending = JSON.parse(original);
    pending.budgets.legal_moves_p95_ms = Number(unsavedValue);
    await raw.fill(JSON.stringify(pending, null, 2));
    await expect(publish).toBeDisabled();
    await activate(page.locator('.raw-json-fallback').getByRole('button', {name:'طبّق JSON الصحيح', exact:true}));
    await expect(field).toHaveValue(unsavedValue);
    await activate(save);
    await expect(validate).toBeEnabled();
    await expect(publish).toBeDisabled();
    await activate(validate);
    await expect(compile).toBeEnabled();
    await activate(compile);
    await expect(publish).toBeEnabled();
    expect(publishRequests).toBe(0);
  });

  test(`Settings clears proof on an unavailable identity check and retains raw text ${mode}`, async ({page}, testInfo) => {
    const {activate, draftId, openRaw, raw, validate, compile, publish, proof} =
      await openDraftProof(page, testInfo, 19);
    await openRaw();
    const original = await raw.inputValue();
    const invalid = original.slice(0, -1);
    await page.route(compileBundle, route => deliverPublishableCompilation(route));
    const path = `${registry}/profiles/${draftId}`;
    const unavailable = await holdReply(page, path, 'GET', {status:503, json:{detail:'synthetic read failure'}});
    try {
      await activate(compile);
      await unavailable.requested;
      await raw.fill(invalid);
      await unavailable.finish();
    } finally {
      unavailable.release();
    }
    await expect(page.getByRole('alert').filter({hasText:'تعذّر التحقق من النسخة بعد التجميع.'})).toBeVisible();
    await expect(raw).toHaveValue(invalid);
    await expect(proof.getByText(/حزمة المعاينة/)).toHaveCount(0);
    await expect(publish).toBeDisabled();
    await raw.fill(original);
    await expect(validate).toBeEnabled();
    await expect(compile).toBeDisabled();
    await activate(validate);
    await expect(compile).toBeEnabled();
    await activate(compile);
    await expect(publish).toBeEnabled();
  });
}

for (const mode of ['desktop', '@mobile']) {
  for (const patchFirst of [true, false]) {
    test(`Settings reconciles a save after a superseded switch with ${patchFirst ? 'PATCH' : 'revision'} first ${mode}`, async ({page}, testInfo) => {
      const {activate, revisions, draftId, publishedId, field, discard, stay, overview, save} = await openDraft(page, testInfo, patchFirst ? 5 : 6);
      const patchPath = `${profiles}/${draftId}`;
      const patch = await holdReply(page, patchPath, 'PATCH');
      const revision = await holdReply(page, `${registry}/profiles/${publishedId}`);
      let savedEtag: number;
      try {
        await field.fill(unsavedValue);
        await activate(save);
        await patch.requested;
        await revisions.selectOption(publishedId);
        await activate(discard);
        await revision.requested;
        await activate(overview);
        await expect(stay).toBeFocused();
        if (!patchFirst) await revision.finish();
        savedEtag = (await (await patch.finish()).json()).etag;
        await activate(stay);
        await expect(overview).toBeFocused();
        if (patchFirst) await revision.finish();
        await expect(revisions).toHaveValue(draftId);
        await expect(field).toHaveValue(unsavedValue);
      } finally {
        patch.release();
        revision.release();
      }
      await expect(field).toBeEnabled();
      await field.fill('0.81');
      const next = page.waitForResponse(response => new URL(response.url()).pathname === patchPath && response.request().method() === 'PATCH');
      await activate(save);
      const response = await next;
      expect(response.status()).toBe(200);
      expect(response.request().postDataJSON().expectedEtag).toBe(savedEtag);
      await expect(field).toBeEnabled();
      await expect(save).toBeDisabled();
      const success = page.getByText('انحفظت مسودة جديدة. ما تغيّر تشغيل المحرك ولا نُشر شيء.', {exact: true});
      await expect(success).toBeVisible();
      await revisions.selectOption(publishedId);
      await expect(revisions).toHaveValue(publishedId);
      await expect(success).toHaveCount(0);
    });
  }

  test(`Settings keeps the acknowledged ETag when a save refresh fails ${mode}`, async ({page}, testInfo) => {
    const {activate, draftId, field, save} = await openDraft(page, testInfo, 7);
    const patchPath = `${profiles}/${draftId}`;
    const patchResponse = () => page.waitForResponse(response => new URL(response.url()).pathname === patchPath && response.request().method() === 'PATCH');
    const refreshPath = `${registry}/profiles`;
    const failedRefresh = page.waitForResponse(response => new URL(response.url()).pathname === refreshPath && response.status() === 503);
    await page.route(url => url.pathname === refreshPath, route => route.fulfill({
      status: 503, json: {detail: 'Synthetic Settings list refresh refused'},
    }), {times: 1});
    await field.fill(unsavedValue);
    const first = patchResponse();
    await activate(save);
    expect((await first).status()).toBe(200);
    const acknowledged = await (await first).json();
    await failedRefresh;
    await expect(field).toBeEnabled();
    await expect(field).toHaveValue(unsavedValue);
    await field.fill('0.81');
    const second = patchResponse();
    await activate(save);
    expect((await second).status()).toBe(200);
    expect((await second).request().postDataJSON().expectedEtag).toBe(acknowledged.etag);
    const updated = await (await second).json();
    await expect(field).toBeEnabled();
    updated.payload.budgets.legal_moves_p95_ms = 0.82;
    const external = await page.request.patch(patchPath, {data: {payload:updated.payload, expectedEtag:updated.etag}});
    expect(external.status()).toBe(200);
    await field.fill('0.83');
    const conflict = patchResponse();
    await activate(save);
    expect((await conflict).status()).toBe(409);
    await expect(field).toHaveValue('0.83');
    await expect(save).toBeEnabled();
  });

  for (const fails of [false, true]) {
    test(`Settings ignores an outgoing comparison ${fails ? 'failure' : 'success'} ${mode}`, async ({page}, testInfo) => {
      const {activate, revisions, publishedId, field, compare} = await openDraft(page, testInfo, fails ? 9 : 8);
      const revision = await holdReply(page, `${registry}/profiles/${publishedId}`);
      const comparePath = `${registry}/profiles:compare`;
      const drawer = page.getByRole('dialog', {name: 'مقارنة نسختين'});
      const comparisonError = 'Synthetic outgoing comparison refused';
      try {
        await revisions.selectOption(publishedId);
        await revision.requested;
        await expect(field).toBeDisabled();
        // The reviewed UI lets this action start against the outgoing revision.
        if (await compare.isEnabled()) {
          const outgoing = await holdReply(page, comparePath, 'GET', fails ? {status:503, json:{detail:comparisonError}} : undefined);
          try {
            await activate(compare);
            await outgoing.requested;
            await revision.finish();
            await expect(revisions).toHaveValue(publishedId);
            await outgoing.finish();
          } finally {
            outgoing.release();
          }
        } else {
          await revision.finish();
          await expect(revisions).toHaveValue(publishedId);
        }
        await expect(drawer).toHaveCount(0, {timeout: 5_000});
        await expect(page.getByText(comparisonError, {exact:true})).toHaveCount(0, {timeout: 5_000});
      } finally {
        revision.release();
      }
      await activate(compare);
      await expect(drawer).toBeVisible();
      await page.keyboard.press('Escape');
      await expect(drawer).toHaveCount(0);
      await expect(compare).toBeFocused();
    });
  }

  for (const operation of ['compose', 'rollback']) {
    test(`Settings confirmation outranks a delayed bundle ${operation} ${mode}`, async ({page}, testInfo) => {
      const {activate, field, overview, alert, stay} = await openDraft(page, testInfo, operation === 'compose' ? 10 : 11);
      const bundlePath = `${registry}/bundles`;
      const bundles = await page.request.get(bundlePath);
      expect(bundles.ok()).toBe(true);
      const {items} = await bundles.json();
      const published = items.filter((item: {status:string}) => item.status === 'published');
      const result = {...published[0], status:'draft', revisionId:'synthetic-bundle-drawer'};
      const rollback = page.locator('.bundle-rollback select');
      const path = operation === 'compose' ? bundlePath : `${bundlePath}/${await rollback.inputValue()}:rollback`;
      const action = page.getByRole('button', {name:operation === 'compose' ? 'اجمع التغييرات' : 'جهّز الرجوع', exact:true});
      const control = page.locator(operation === 'compose' ? '.bundle-control .governance-actions > button' : '.bundle-rollback > button');
      const drawer = page.getByRole('dialog', {name:operation === 'compose' ? 'حزمة إعدادات مسودة' : 'رجوع لحزمة سابقة'});
      await field.fill(unsavedValue);
      const pending = await holdReply(page, path, 'POST', {status:201, json:result});
      try {
        await activate(action);
        await pending.requested;
        await activate(overview);
        await expect(stay).toBeFocused();
        const refreshed = page.waitForResponse(response => new URL(response.url()).pathname === bundlePath && response.request().method() === 'GET');
        await pending.finish();
        expect((await refreshed).ok()).toBe(true);
        await (await refreshed).finished();
        // The mutation should finish refreshing even when its drawer no longer owns focus.
        await expect(control).toBeEnabled();
        await expect(stay).toBeFocused({timeout: 5_000});
        await expect(drawer).toHaveCount(0);
        await page.keyboard.press('Escape');
        await expect(alert).toHaveCount(0);
        await expect(overview).toBeFocused();
        await expect(field).toHaveValue(unsavedValue);
      } finally {
        pending.release();
      }
      await page.route(url => url.pathname === path, route => route.fulfill({status:201, json:result}), {times:1});
      await activate(action);
      await expect(drawer).toBeVisible();
      await page.keyboard.press('Escape');
      await expect(drawer).toHaveCount(0);
    });
  }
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
    const refresh = await holdReply(page, `${registry}/profiles`);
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
