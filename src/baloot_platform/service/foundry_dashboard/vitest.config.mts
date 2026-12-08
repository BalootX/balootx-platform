import {readFileSync} from 'node:fs';
import {fileURLToPath} from 'node:url';
import {defineConfig} from 'vitest/config';

const root = new URL('../../../../', import.meta.url);
const {layers} = JSON.parse(readFileSync(new URL('.github/test-budgets.json', root), 'utf8'));

export default defineConfig({
  root: fileURLToPath(root),
  test: {
    include: ['tests/frontend/**/*.{test,spec}.{ts,tsx}'],
    retry: 0,
    testTimeout: layers.component.timeout_seconds * 1000,
  },
});
