import {expect} from '@playwright/test';
import {test} from './openapiFixtures';

test('the default served dashboard gives recovery guidance on a request timeout', async ({page}, testInfo) => {
  await page.addInitScript(() => {
    const deadlines = new WeakMap<AbortSignal, AbortController>();
    const timeout = AbortSignal.timeout.bind(AbortSignal);
    AbortSignal.timeout = (milliseconds) => {
      const controller = new AbortController();
      const timer = timeout(milliseconds);
      timer.addEventListener('abort', () => controller.abort(timer.reason), {once: true});
      deadlines.set(controller.signal, controller);
      return controller.signal;
    };

    const fetchFromBrowser = window.fetch.bind(window);
    window.fetch = (input, init) => {
      // Expire this request's real signal at the fetch boundary, without waiting on the clock.
      if (input === '/api/v2/foundry-profile' && init?.signal) {
        deadlines.get(init.signal)?.abort(new DOMException('Controlled deadline', 'TimeoutError'));
      }
      return fetchFromBrowser(input, init);
    };
  });

  const response = await page.goto('/foundry');
  expect(response?.ok()).toBe(true);
  await expect(page.locator('.notice-region').getByText(
    'انتهت مهلة الطلب. حدّث الصفحة وتحقّق من النتيجة قبل إعادة المحاولة.', {exact: true},
  )).toBeVisible();
  await page.screenshot({path: testInfo.outputPath('audit-foundry-request-timeout.png')});
});
