import {execFileSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {appendFile, copyFile, mkdir, mkdtemp, readdir, readFile, rm, writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {dirname, isAbsolute, join, relative, resolve, sep} from 'node:path';
import {fileURLToPath} from 'node:url';
import {createClient} from '@hey-api/openapi-ts';
import configuredClient from '../openapi-ts.config.mjs';
import {generatedProvenance, generatedSourcePackage} from './generated-source-provenance.mjs';

const userConfig = await configuredClient;
if (Array.isArray(userConfig) || typeof userConfig?.output?.path !== 'string' || !userConfig.output.path) {
  throw new Error('The BalootX OpenAPI generator requires one object output configuration.');
}

const dashboardRoot = fileURLToPath(new URL('../', import.meta.url));
const trackedOutput = resolve(userConfig.output.path);
if (trackedOutput !== resolve(dashboardRoot, generatedProvenance.output)) {
  throw new Error('The Foundry OpenAPI output does not match the provenance directory.');
}
const sources = join(dashboardRoot, 'src');
for (const source of await listFiles(sources)) {
  if (/\.(?:[cm]?[jt]s|[jt]sx|vue|svelte|css|html)$/.test(source)) {
    const path = join(sources, source);
    generatedSourcePackage(dashboardRoot, path, await readFile(path, 'utf8'));
  }
}
const temporaryRoot = await mkdtemp(join(tmpdir(), 'balootx-openapi-'));
const temporaryOutput = join(temporaryRoot, 'generated');

try {
  await createClient({
    ...userConfig,
    logs: {file: false, level: 'silent'},
    output: {...userConfig.output, path: temporaryOutput},
  });

  const [trackedFiles, temporaryFiles] = await Promise.all([
    listFiles(trackedOutput),
    listFiles(temporaryOutput),
  ]);
  const allFiles = [...new Set([...trackedFiles, ...temporaryFiles])].sort();
  const failures = [];

  for (const file of allFiles) {
    const tracked = trackedFiles.includes(file)
      ? await readFile(join(trackedOutput, file))
      : null;
    const generated = temporaryFiles.includes(file)
      ? await readFile(join(temporaryOutput, file))
      : null;
    if (tracked === null) {
      failures.push(`missing tracked file: ${file}`);
    } else if (generated === null) {
      failures.push(`stale tracked file: ${file}`);
    } else if (!tracked.equals(generated)) {
      failures.push(
        `changed file: ${file} (${digest(tracked)} != ${digest(generated)})`,
      );
    }
  }

  if (failures.length > 0) {
    if (process.env.BALOOT_STAGE_OPENAPI_REPAIR === '1') {
      await stageRepair(temporaryFiles);
    }
    throw new Error(
      `Generated OpenAPI client drift detected:\n- ${failures.join('\n- ')}\n` +
        'Run `npm run generate:api` and review the complete generated change.',
    );
  }

  process.stdout.write(
    `Generated OpenAPI client is current (${trackedFiles.length} files).\n`,
  );
} finally {
  const safePrefix = `${resolve(tmpdir())}${sep}balootx-openapi-`;
  if (!resolve(temporaryRoot).startsWith(safePrefix)) {
    throw new Error(`Refusing to remove unexpected temporary path: ${temporaryRoot}`);
  }
  await rm(temporaryRoot, {recursive: true, force: true});
}

async function listFiles(root) {
  const files = [];
  await walk(root, files);
  return files.sort();

  async function walk(directory, output) {
    let entries;
    try {
      entries = await readdir(directory, {withFileTypes: true});
    } catch (error) {
      if (error?.code === 'ENOENT') return;
      throw error;
    }
    for (const entry of entries.sort((left, right) => left.name.localeCompare(right.name))) {
      const path = join(directory, entry.name);
      if (entry.isDirectory()) {
        await walk(path, output);
      } else if (entry.isFile()) {
        output.push(relative(root, path).split(sep).join('/'));
      }
    }
  }
}

function digest(value) {
  return sha256(value).slice(0, 12);
}

function sha256(value) {
  return createHash('sha256').update(value).digest('hex');
}

async function stageRepair(files) {
  const {
    GITHUB_ACTIONS: actions, GITHUB_WORKSPACE: workspace, GITHUB_SHA: expectedHead,
    GITHUB_REPOSITORY: repository, GITHUB_JOB: job, GITHUB_RUN_ID: runId,
    GITHUB_RUN_ATTEMPT: runAttempt, GITHUB_OUTPUT: output, RUNNER_TEMP: runnerTemp,
  } = process.env;
  const gitId = /^[a-f0-9]{40}$/;
  const positiveId = /^[1-9][0-9]*$/;
  if (actions !== 'true' || job !== 'foundry' ||
      !/^[\w.-]+\/[\w.-]+$/.test(repository ?? '') ||
      !gitId.test(expectedHead ?? '') || !positiveId.test(runId ?? '') ||
      !positiveId.test(runAttempt ?? '') ||
      ![workspace, output, runnerTemp].every(path => path && isAbsolute(path))) {
    throw new Error('Invalid Foundry OpenAPI repair provenance.');
  }

  const git = (args, input) => execFileSync('git', args, {cwd: workspace, input, encoding: 'utf8'}).trim();
  const [sourceHead, sourceTree] = git(['rev-parse', 'HEAD', 'HEAD^{tree}']).split(/\r?\n/);
  if (sourceHead !== expectedHead || !gitId.test(sourceTree ?? '')) {
    throw new Error('Foundry OpenAPI repair does not match the GitHub checkout.');
  }
  if (files.length === 0 || files.some(file => !/^(?:[\w-]+\/)*[\w-]+(?:\.[\w-]+)*\.ts$/.test(file))) {
    throw new Error('Expected generated TypeScript files for the Foundry OpenAPI repair.');
  }

  const openapiSha256 = await checkoutDigest(userConfig.input);
  const packageLockSha256 = await checkoutDigest(fileURLToPath(new URL('../package-lock.json', import.meta.url)));
  const receipt = {sourceHead, sourceTree, openapiSha256, packageLockSha256, repository, job, runId, runAttempt};
  const repair = await mkdtemp(join(runnerTemp, 'foundry-openapi-repair-'));
  try {
    for (const file of files) {
      const destination = join(repair, 'generated', file);
      await mkdir(dirname(destination), {recursive: true});
      await copyFile(join(temporaryOutput, file), destination);
    }
    await writeFile(join(repair, 'source.json'), JSON.stringify(receipt, null, 2) + '\n');
    await appendFile(output, `openapi-repair-path=${repair}\n`);
  } catch (error) {
    await rm(repair, {recursive: true, force: true});
    throw error;
  }

  async function checkoutDigest(path) {
    const checkoutPath = relative(workspace, path).split(sep).join('/');
    if (!checkoutPath || isAbsolute(checkoutPath) || checkoutPath.startsWith('../')) {
      throw new Error('Foundry OpenAPI repair input is outside the GitHub checkout.');
    }
    const bytes = await readFile(path);
    if (git(['hash-object', '--stdin'], bytes) !== git(['rev-parse', `${sourceHead}:${checkoutPath}`])) {
      throw new Error(`Foundry OpenAPI repair input differs from the GitHub checkout: ${checkoutPath}`);
    }
    return sha256(bytes);
  }
}
