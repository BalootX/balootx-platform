import {execFileSync, spawnSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {copyFileSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {expect, test} from 'vitest';

test.each([
  ['clean', ''],
  ['drift', 'Generated OpenAPI client drift detected'],
  ['generator failure', 'Synthetic generator failure'],
  ['wrong checkout', 'does not match the GitHub checkout'],
  ['modified lockfile', 'input differs from the GitHub checkout'],
])('Foundry OpenAPI repair stages only verified drift (%s)', (scenario, error) => {
  const root = mkdtempSync(join(tmpdir(), 'foundry-openapi-test-'));
  try {
    const workspace = join(root, 'checkout');
    const dashboard = join(workspace, 'dashboard');
    const runnerTemp = join(root, 'runner');
    const output = join(root, 'step-output');
    const sdk = join(dashboard, 'generated');
    const stub = join(dashboard, 'node_modules', '@hey-api', 'openapi-ts');
    const schema = '{}\n';
    const lockfile = '{"lockfileVersion":3}\n';
    const generated = 'export type Result = string;\n';
    for (const directory of [join(dashboard, 'scripts'), runnerTemp, join(sdk, 'core'), stub]) {
      mkdirSync(directory, {recursive: true});
    }
    const script = 'scripts/check-generated-api.mjs';
    copyFileSync(
      new URL('../../src/baloot_platform/service/foundry_dashboard/scripts/check-generated-api.mjs', import.meta.url),
      join(dashboard, script),
    );
    writeFileSync(join(workspace, 'openapi.json'), schema);
    writeFileSync(join(dashboard, 'package-lock.json'), lockfile);
    writeFileSync(join(sdk, 'core', 'sdk.gen.ts'), scenario === 'clean' ? generated : '// stale bytes\n');
    if (scenario === 'drift') writeFileSync(join(sdk, 'stale.gen.ts'), '// removed by the generator\n');
    writeFileSync(join(dashboard, 'openapi-ts.config.mjs'), `
      import {resolve} from 'node:path';
      export default {input: resolve('../openapi.json'), output: {path: resolve('generated')}};
    `);
    writeFileSync(join(stub, 'package.json'), '{"type":"module","exports":"./index.mjs"}');
    writeFileSync(join(stub, 'index.mjs'), `
      import {mkdirSync, writeFileSync} from 'node:fs';
      import {join} from 'node:path';
      export function createClient({output}) {
        mkdirSync(join(output.path, 'core'), {recursive: true});
        writeFileSync(join(output.path, 'core', 'sdk.gen.ts'), ${JSON.stringify(generated)});
        if (process.env.FOUNDRY_TEST_GENERATOR_FAILURE === '1') throw new Error('Synthetic generator failure');
      }
    `);
    writeFileSync(output, '');

    const git = (...args: string[]) => execFileSync('git', args, {cwd: workspace, encoding: 'utf8'}).trim();
    git('init', '--quiet', '--template=', '--object-format=sha1');
    git('-c', 'core.autocrlf=false', 'add', 'openapi.json', 'dashboard/package-lock.json');
    git('-c', 'user.name=Foundry Test', '-c', 'user.email=fixture@example.invalid',
        '-c', 'commit.gpgsign=false', 'commit', '--quiet', '--no-verify', '-m', 'Synthetic inputs');
    const sourceHead = git('rev-parse', 'HEAD');
    if (scenario === 'modified lockfile') writeFileSync(join(dashboard, 'package-lock.json'), '{}\n');
    const result = spawnSync(process.execPath, [script], {
      cwd: dashboard,
      encoding: 'utf8',
      env: {
        ...process.env,
        BALOOT_STAGE_OPENAPI_REPAIR: '1',
        FOUNDRY_TEST_GENERATOR_FAILURE: scenario === 'generator failure' ? '1' : '0',
        GITHUB_ACTIONS: 'true',
        GITHUB_WORKSPACE: workspace,
        GITHUB_SHA: scenario === 'wrong checkout' ? '0'.repeat(40) : sourceHead,
        GITHUB_REPOSITORY: 'example/synthetic',
        GITHUB_JOB: 'foundry',
        GITHUB_RUN_ID: '42',
        GITHUB_RUN_ATTEMPT: '2',
        GITHUB_OUTPUT: output,
        RUNNER_TEMP: runnerTemp,
      },
    });
    expect(result.status, result.stderr).toBe(error ? 1 : 0);
    expect(result.stderr).toContain(error);

    const stage = readFileSync(output, 'utf8');
    if (scenario !== 'drift') {
      expect(stage).toBe('');
      expect(readdirSync(runnerTemp)).toEqual([]);
      return;
    }
    const [directory] = readdirSync(runnerTemp);
    const repair = join(runnerTemp, directory);
    expect(stage).toBe(`openapi-repair-path=${repair}\n`);
    expect(readdirSync(repair).sort()).toEqual(['generated', 'source.json']);
    expect(readdirSync(join(repair, 'generated'))).toEqual(['core']);
    expect(readFileSync(join(repair, 'generated', 'core', 'sdk.gen.ts'), 'utf8')).toBe(generated);
    const sha256 = (value: string) => createHash('sha256').update(value).digest('hex');
    expect(JSON.parse(readFileSync(join(repair, 'source.json'), 'utf8'))).toEqual({
      sourceHead,
      sourceTree: git('rev-parse', 'HEAD^{tree}'),
      openapiSha256: sha256(schema),
      packageLockSha256: sha256(lockfile),
      repository: 'example/synthetic',
      job: 'foundry',
      runId: '42',
      runAttempt: '2',
    });
  } finally {
    rmSync(root, {recursive: true, force: true});
  }
});
