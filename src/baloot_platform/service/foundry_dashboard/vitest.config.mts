import {fileURLToPath} from 'node:url';
import {defineConfig} from 'vitest/config';

export default defineConfig({
  root: fileURLToPath(new URL('../../../..', import.meta.url)),
  test: {
    include: ['tests/frontend/**/*.{test,spec}.{ts,tsx}'],
    retry: 0,
    testTimeout: 15_000,
  },
});
