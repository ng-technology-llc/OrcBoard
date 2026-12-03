#!/usr/bin/env node
import { spawnSync } from 'node:child_process';
import { existsSync, mkdirSync, readdirSync } from 'node:fs';
import { resolve, dirname, delimiter, basename } from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const UI_DIR = resolve(__dirname, '..');

const STEPS = [
  {
    name: 'gen-types',
    script: 'scripts/gen-types.mjs',
    command: 'node scripts/gen-types.mjs',
    optional: true,
  },
  {
    name: 'tsc',
    command: 'tsc --noEmit',
  },
  {
    name: 'oxlint',
    command: 'oxlint',
  },
  {
    name: 'eslint',
    command: 'eslint .',
  },
  {
    name: 'check-registry',
    script: 'scripts/check-registry.mjs',
    command: 'node scripts/check-registry.mjs',
    optional: true,
  },
  {
    name: 'quarantine',
    script: 'scripts/quarantine.mjs',
    command: 'node scripts/quarantine.mjs',
    optional: true,
  },
  {
    name: 'vitest',
    command: 'vitest run --reporter=default --reporter=json --outputFile=.reports/vitest.json',
  },
  {
    name: 'build',
    command: 'vite build',
  },
  {
    name: 'perf-budget',
    script: 'scripts/perf-budget.mjs',
    command: 'node scripts/perf-budget.mjs',
    optional: true,
  },
];

const STEP_NAMES = STEPS.map((s) => s.name);

let fromStep = null;
let onlyStep = null;

const args = process.argv.slice(2);
for (let i = 0; i < args.length; i++) {
  const arg = args[i];
  if (arg === '--from') {
    if (i + 1 >= args.length) {
      console.error('缺少参数值：--from');
      process.exit(1);
    }
    fromStep = args[++i];
  } else if (arg.startsWith('--from=')) {
    fromStep = arg.slice(7);
  } else if (arg === '--only') {
    if (i + 1 >= args.length) {
      console.error('缺少参数值：--only');
      process.exit(1);
    }
    onlyStep = args[++i];
  } else if (arg.startsWith('--only=')) {
    onlyStep = arg.slice(7);
  } else {
    console.error(`未知参数：${arg}`);
    process.exit(1);
  }
}

if (fromStep && onlyStep) {
  console.error('--from 和 --only 不能同时使用');
  process.exit(1);
}

let stepsToRun = STEPS;

if (onlyStep) {
  if (!STEP_NAMES.includes(onlyStep)) {
    console.error(`未知步骤：${onlyStep}。可选步骤：${STEP_NAMES.join(', ')}`);
    process.exit(1);
  }
  stepsToRun = STEPS.filter((s) => s.name === onlyStep);
} else if (fromStep) {
  const fromIndex = STEPS.findIndex((s) => s.name === fromStep);
  if (fromIndex === -1) {
    console.error(`未知步骤：${fromStep}。可选步骤：${STEP_NAMES.join(', ')}`);
    process.exit(1);
  }
  stepsToRun = STEPS.slice(fromIndex);
}

/** ui/ 下有没有 vitest 用例（#2825）：只看磁盘，不看 vitest 的退出码。 */
function hasVitestFiles(dir) {
  return readdirSync(dir, { withFileTypes: true }).some((entry) => {
    if (entry.isDirectory()) {
      return entry.name !== 'node_modules' && entry.name !== 'dist' && hasVitestFiles(resolve(dir, entry.name));
    }
    return /\.(?:test|spec)\./.test(entry.name);
  });
}

const binDir = resolve(UI_DIR, 'node_modules', '.bin');
const env = {
  ...process.env,
  PATH: binDir + delimiter + (process.env.PATH || ''),
};

for (const step of stepsToRun) {
  if (step.optional && step.script) {
    const scriptPath = resolve(UI_DIR, step.script);
    if (!existsSync(scriptPath)) {
      console.log(`跳过：${basename(step.script)}（还没有）`);
      continue;
    }
  }

  if (step.name === 'vitest') {
    if (!hasVitestFiles(UI_DIR)) {
      console.log('vitest：ui/ 没有测试，跳过');
      continue;
    }
    mkdirSync(resolve(UI_DIR, '.reports'), { recursive: true });
  }

  const res = spawnSync(step.command, {
    shell: true,
    cwd: UI_DIR,
    stdio: 'inherit',
    env,
  });

  const exitCode = res.status !== null ? res.status : 1;
  if (exitCode !== 0) {
    console.error(`检查失败：${step.name}（退出码 ${exitCode}）`);
    process.exit(exitCode);
  }
}
