import {createHash} from 'node:crypto';
import {readFile} from 'node:fs/promises';
import {join} from 'node:path';
import {defineConfig, normalizePath, type Plugin} from 'vite';
import react from '@vitejs/plugin-react';
import attribution from './frontend-attribution.json' with {type: 'json'};
import frontendNotices from './frontend-notices.json' with {type: 'json'};
import {generatedSourcePackage} from './scripts/generated-source-provenance.mjs';

const outsideServedOutput = new Set(
  Object.entries(attribution.packages).flatMap(([name, {findings}]) =>
    findings.flatMap(finding => 'locations' in finding && finding.disposition === 'outside-served-output'
      ? (finding.locations ?? []).map(location =>
          `${name}/${location.replace(/\.map(?:#\d+)*::.*$|:\d+$/u, '')}`)
      : [])),
);

export function checkBundledNotices(notices: Readonly<Record<string, string>> = frontendNotices): Plugin {
  let dashboardRoot: string;
  let noticeDirectory: string;
  return {
    name: 'foundry-bundled-notices',
    apply: 'build',
    enforce: 'pre',
    configResolved({configFile, root, publicDir}) {
      dashboardRoot = configFile ? normalizePath(configFile).replace(/\/[^/]+$/, '') : root;
      noticeDirectory = publicDir;
    },
    async buildStart() {
      if (!noticeDirectory) this.error('Foundry builds require the generated public notice directory.');
      const notice = await readFile(join(noticeDirectory, 'THIRD-PARTY-NOTICES.txt'));
      const digest = createHash('sha256').update(notice).digest('hex');
      if (digest !== attribution.noticeSha256) {
        this.error('Foundry public notice differs from the generated notice. Regenerate the npm notices.');
      }
    },
    transform(source, id) {
      const path = normalizePath(id.split('?', 1)[0]);
      if (path.startsWith('\0') || path.includes('/node_modules/')) return;
      generatedSourcePackage(dashboardRoot, path, source);
    },
    generateBundle(_options, bundle) {
      const missing = new Set<string>();
      for (const chunk of Object.values(bundle)) {
        if (chunk.type !== 'chunk') continue;
        const packages = chunk.moduleIds.flatMap(id => {
          const normalized = id.replaceAll('\\', '/');
          const installed = normalized.split('/node_modules/').at(-1);
          if (installed && outsideServedOutput.has(installed.split('?', 1)[0])) {
            this.error(`Foundry bundles a file classified as outside its served output: ${installed}.`);
          }
          const packageName = normalized.includes('/node_modules/')
            ? /^(?:@[^/]+\/)?[^/?]+/.exec(installed ?? '')?.[0]
            : /^\0(rolldown|vite)\//.exec(normalized)?.[1]
              ?? generatedSourcePackage(dashboardRoot, normalized.split('?', 1)[0], '');
          return packageName ? [packageName] : [];
        });
        // Rolldown can emit the runtime as a separate synthetic chunk.
        if (chunk.name === 'rolldown-runtime') packages.push('rolldown');
        for (const name of packages) {
          if (!Object.hasOwn(notices, name)) missing.add(name);
        }
      }
      if (missing.size) {
        this.error(
          `Missing Foundry frontend notices for bundled packages: ${[...missing].sort().join(', ')}. `
          + 'Add them to frontend-notices.json and regenerate the notices.',
        );
      }
    },
  };
}

export default defineConfig({
  base: '/foundry-assets/',
  plugins: [react(), checkBundledNotices()],
  build: {
    outDir: '../static/foundry',
    emptyOutDir: true,
    sourcemap: false,
    assetsDir: 'assets',
    rolldownOptions: {
      output: {
        codeSplitting: {
          groups: [
            {name: 'react', test: /node_modules[\\/]react(?:-dom)?[\\/]/, priority: 2},
            {name: 'tanstack', test: /node_modules[\\/]@tanstack[\\/]/, priority: 1},
          ],
        },
      },
    },
  },
});
