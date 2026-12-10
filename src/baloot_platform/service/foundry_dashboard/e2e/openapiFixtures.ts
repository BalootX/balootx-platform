import {test as base, type BrowserContext, type Page} from '@playwright/test';
import {spawnSync} from 'node:child_process';
import {readFile} from 'node:fs/promises';
import {fileURLToPath} from 'node:url';

const validator = fileURLToPath(
  new URL('../../../../../tests/browser/validate_foundry_api_fixtures.py', import.meta.url),
);

export function validateApiFixtures(serializedFixtures: string) {
  const result = spawnSync('python', ['-IB', validator], {
    input: serializedFixtures, encoding: 'utf8', timeout: 30_000,
  });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error(result.stderr.trim() || 'Foundry API fixture validator failed');
}

type WatchRoutes = (target: Page | BrowserContext) => void;

export const test = base.extend<{watchApiFixtures: WatchRoutes}>({
  watchApiFixtures: async ({}, use) => {
    const fixtures = new Set<string>();
    const watch: WatchRoutes = (target) => {
      const register = target.route.bind(target);
      const unregister = target.unroute.bind(target);
      type Handler = Parameters<Page['route']>[1];
      const handlers = new WeakMap<Handler, Handler>();
      target.route = (url, handler, options) => {
        let wrapped = handlers.get(handler);
        if (!wrapped) {
          wrapped = async (route, request) => {
            const path = new URL(request.url()).pathname;
            if (path.startsWith('/api/')) {
              const fulfill = route.fulfill.bind(route);
              route.fulfill = async (options = {}) => {
                const {json, response} = options;
                const status = options.status ?? response?.status() ?? 200;
                const headers = {...response?.headers(), ...options.headers};
                const contentType = options.contentType ?? Object.entries(headers)
                  .find(([name]) => name.toLowerCase() === 'content-type')?.[1];
                const mediaType = contentType?.split(';')[0].trim().toLowerCase()
                  ?? (json === undefined ? '' : 'application/json');
                const raw = options.path ? await readFile(options.path)
                  : options.body ?? (json === undefined ? await response?.body() : undefined);
                const body = raw?.toString() ?? (json === undefined ? null : JSON.stringify(json));
                fixtures.add(JSON.stringify({method: request.method(), path, status, mediaType, body}));
                await fulfill(options);
              };
            }
            await handler(route, request);
          };
          handlers.set(handler, wrapped);
        }
        return register(url, wrapped, options);
      };

      target.unroute = (url, handler) => unregister(url, handler && (handlers.get(handler) ?? handler));
    };
    await use(watch);
    // Validate after the interaction so schema checks do not affect latency samples.
    if (fixtures.size) validateApiFixtures(`[${[...fixtures].join(',')}]`);
  },

  context: async ({context, watchApiFixtures}, use) => {
    watchApiFixtures(context);
    context.on('page', watchApiFixtures);
    await use(context);
  },
});
