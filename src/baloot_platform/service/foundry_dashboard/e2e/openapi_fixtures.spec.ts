import {expect} from '@playwright/test';
import {readFileSync, readdirSync} from 'node:fs';
import {join} from 'node:path';
import {fileURLToPath} from 'node:url';
import {test, validateApiFixtures} from './openapiFixtures';
import {exactResultEvidence} from './researchApiFixtures';

test('OpenAPI fixture check rejects a schema-2 result without truthLabel', () => {
  const fixture = {
    method: 'GET', path: '/api/v2/research-results/LAF-0000000001', status: 200, mediaType: 'application/json',
    body: {
      ...exactResultEvidence(), resultCode: 'LAF-0000000001',
      runCode: 'RUN-000000000001', recipeCode: 'RCP-000001',
    },
  };
  const stringify = (value: Omit<typeof fixture, 'body'> & {body: unknown}) =>
    JSON.stringify([{...value, body: JSON.stringify(value.body)}]);

  expect(() => validateApiFixtures(stringify({
    ...fixture, body: {...fixture.body, truthLabel: 'exact_optimal'},
  }))).not.toThrow();
  expect(() => validateApiFixtures(stringify(fixture))).toThrow(/truthLabel.*required property/);
  expect(() => validateApiFixtures(stringify({...fixture, method: 'DELETE'}))).toThrow(/no OpenAPI operation/);
  expect(() => validateApiFixtures(stringify({...fixture, path: '/api/v2/unknown-fixture'})))
    .toThrow(/no unambiguous OpenAPI path/);
});

test('Foundry specs register with the OpenAPI fixture check', () => {
  const suite = fileURLToPath(new URL('.', import.meta.url));
  for (const file of readdirSync(suite, {recursive: true, withFileTypes: true})) {
    if (!file.isFile() || !/\.(spec|test)\.[cm]?[jt]sx?$/.test(file.name)) continue;
    const source = readFileSync(join(file.parentPath, file.name), 'utf8');
    expect(source, file.name).toMatch(/import\s*\{\s*test\b[^}]*\}\s*from\s*['"][./]+openapiFixtures['"]/);
  }
});
