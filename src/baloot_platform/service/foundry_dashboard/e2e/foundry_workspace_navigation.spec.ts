import {expect, type Locator, type Page} from '@playwright/test';
import {test} from './openapiFixtures';

const workspaceLabels = [
  'نظرة عامة',
  'مختبر البحث',
  'التوليد والتأهيل',
  'مكتبة اللفات',
  'مكتبة الصكات',
  'الفيديوهات',
  'الإعدادات والقواعد',
];

function workspaceNavigation(page: Page) {
  return page.getByRole('navigation', {name: 'وش تبي تسوي؟'});
}

async function expectKeyboardOrder(page: Page, buttons: Locator) {
  const guide = page.getByRole('banner').getByRole('link');
  await page.keyboard.press('Tab');
  await expect(guide).toBeFocused();
  for (const button of await buttons.all()) {
    await page.keyboard.press('Tab');
    await expect(button).toBeFocused();
  }
}

test('@mobile Overview and its first action are visible on entry with direct touch navigation', async ({page}, testInfo) => {
  await page.goto('/foundry');
  const heading = page.getByRole('heading', {name: 'نظرة واضحة على المصنع'});
  const start = page.getByRole('button', {name: 'ابدأ البحث'});
  await expect(heading).toBeVisible();
  await page.screenshot({path: testInfo.outputPath('overview-390.png')});
  await expect.soft(heading).toBeInViewport({ratio: 1, timeout: 3000});
  await expect.soft(start).toBeInViewport({ratio: 1, timeout: 3000});

  const settings = workspaceNavigation(page).getByRole('button', {name: /الإعدادات والقواعد/});
  await expect(settings).toBeInViewport({ratio: 1});
  await settings.tap();
  await expect(page).toHaveURL(/section=settings$/);
});

for (const width of [320, 390]) {
  test(`@mobile workspace labels have padding and retain keyboard order at ${width} px`, async ({page}, testInfo) => {
    await page.setViewportSize({width, height: 844});
    await page.goto('/foundry?section=laffat');
    await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
    const nav = workspaceNavigation(page);
    const buttons = nav.getByRole('button');
    await expect(nav.locator('button b')).toHaveText(workspaceLabels);
    await page.screenshot({path: testInfo.outputPath(`library-${width}.png`)});

    for (const [index, button] of (await buttons.all()).entries()) {
      const measure = await button.evaluate((element) => {
        const label = element.querySelector('b')!;
        const range = document.createRange();
        range.selectNodeContents(label);
        const {left, right, top, bottom, width, height} = element.getBoundingClientRect();
        return {
          width,
          height,
          padding: Array.from(range.getClientRects(), (rect) =>
            Math.min(rect.left - left, right - rect.right, rect.top - top, bottom - rect.bottom)),
        };
      });
      expect(measure.width).toBeGreaterThanOrEqual(44);
      expect(measure.height).toBeGreaterThanOrEqual(44);
      expect(measure.padding.length).toBeGreaterThan(0);
      for (const padding of measure.padding) {
        expect.soft(padding, `${workspaceLabels[index]} at ${width} px`).toBeGreaterThanOrEqual(5);
      }
    }

    await expectKeyboardOrder(page, buttons);
    await page.keyboard.press('Enter');
    await expect(page).toHaveURL(/section=settings$/);
  });
}

test('keyboard selection announces one current workspace at 1280 px', async ({page}, testInfo) => {
  await page.setViewportSize({width: 1280, height: 900});
  await page.goto('/foundry');
  const nav = workspaceNavigation(page);
  const buttons = nav.getByRole('button');
  await expect(nav.locator('button b')).toHaveText(workspaceLabels);
  await page.screenshot({path: testInfo.outputPath('overview-1280.png')});
  await expect.soft(buttons.first()).toHaveAttribute('aria-current', 'page', {timeout: 3000});

  await expectKeyboardOrder(page, buttons);
  await page.keyboard.press('Enter');
  await expect(page).toHaveURL(/section=settings$/);
  await expect(buttons.last()).toBeFocused();
  await expect(buttons.last()).toHaveAttribute('aria-current', 'page', {timeout: 3000});
  await expect(nav.locator('[aria-current="page"]')).toHaveCount(1);
});

test('@reduced-motion workspace selection scrolls to the top in the activation event', async ({page}) => {
  await page.setViewportSize({width: 390, height: 844});
  await page.goto('/foundry');
  const settings = workspaceNavigation(page).getByRole('button', {name: /الإعدادات والقواعد/});
  const scroll = await settings.evaluate((button: HTMLButtonElement) => {
    window.scrollTo({top: 250, behavior: 'instant'});
    const before = window.scrollY;
    button.click();
    return {before, after: window.scrollY};
  });
  await expect(page).toHaveURL(/section=settings$/);
  expect(scroll.before).toBeGreaterThan(0);
  expect(scroll.after).toBe(0);
});
