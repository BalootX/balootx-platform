import {expect, test, type Locator} from '@playwright/test';

const registry = '/api/v1/configuration-registry';
const profiles = '/api/v2/configuration/profiles';
const savedValue = '0.57';
const unsavedValue = '0.79';

for (const mobile of [false, true]) {
  test(`Settings protects unsaved draft edits ${mobile ? '@mobile' : 'desktop'}`, async ({page}, testInfo) => {
    const active = await page.request.get(`${registry}/resolve`);
    expect(active.ok()).toBe(true);
    const {performance: payload} = (await active.json()).profiles;
    const seed = {family: 'performance', scope: 'room', scopeKey: `unsaved-settings-${testInfo.project.name}`};
    payload.profile.version = mobile ? '99.7.2' : '99.7.1';
    const sourceResponse = await page.request.post(profiles, {data: {...seed, payload, publish: true}});
    expect(sourceResponse.status()).toBe(201);
    payload.profile.status = 'draft';
    payload.budgets.legal_moves_p95_ms = Number(savedValue);
    const draftResponse = await page.request.post(profiles, {data: {...seed, payload, publish: false}});
    expect(draftResponse.status()).toBe(201);
    const draft = await draftResponse.json();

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
      await expect(revisions.locator(`option[value="${draft.revisionId}"]`)).toBeAttached();
      await revisions.selectOption(draft.revisionId);
      await expect(revisions).toHaveValue(draft.revisionId);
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
      await expect(revisions).toHaveValue(draft.revisionId);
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
    const patchUrl = `${profiles}/${draft.revisionId}`;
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
      await expect(revisions).toHaveValue(draft.revisionId);
      await expect(dialog).toHaveCount(0);
    } finally {
      releaseRead();
    }
    await expect(revisions).toHaveValue(published);
    await expect(dialog).toHaveCount(0);
    await revisions.selectOption(draft.revisionId);
    await expect(field).toHaveValue(unsavedValue);
    await expect(save).toBeDisabled();
  });
}
