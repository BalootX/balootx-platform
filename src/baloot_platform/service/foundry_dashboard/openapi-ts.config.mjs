import {dirname, resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {generatedProvenance as provenance} from './scripts/generated-source-provenance.mjs';

const dashboardRoot = dirname(fileURLToPath(import.meta.url));
const {defineConfig} = await import(provenance.package);

export default defineConfig({
  input: resolve(dashboardRoot, '../../../../api/openapi.json'),
  interactive: false,
  logs: {file: false, level: 'warn'},
  output: {
    path: resolve(dashboardRoot, provenance.output),
    clean: true,
    entryFile: true,
    module: {extension: null},
    postProcess: [],
    preferExportAll: true,
    source: false,
    tsConfigPath: resolve(dashboardRoot, 'tsconfig.json'),
  },
  plugins: ['@hey-api/client-fetch', '@hey-api/typescript', '@hey-api/sdk'],
});
