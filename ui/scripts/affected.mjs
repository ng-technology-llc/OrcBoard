#!/usr/bin/env node
import { execSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const INPUT_PATH_RE =
  /(?:ComposeBox|AnswerCard|focus\.ts|ime\.ts|keyboard\.ts|drafts|breakpoints|inputs?|compose)/i;

const SHARED_MODULE_RE =
  /(?:^|\/)(?:ui\/src|src)\/(?:parts|ui|api|model)\/|(?:^|\/)(?:parts|api|model)\//;

const SCREEN_RE = /(?:^|\/)screens\/([^/]+)\//;

/**
 * 根据变动文件列表计算影响面
 * @param {string[]} changedFiles
 * @returns {{ all: boolean, grep: string, shards: number, webkit: boolean }}
 */
export function computeAffected(changedFiles = []) {
  let hasSharedModule = false;
  let hasInputPath = false;
  const screens = new Set();

  for (const file of changedFiles) {
    if (!file || typeof file !== 'string') continue;

    if (INPUT_PATH_RE.test(file)) {
      hasInputPath = true;
    }

    // 检查是否修改了共用模块 parts/、ui/、api/、model/
    // 注意排除仓库根路径前缀 'ui/' 单独存在的情况，除非是 ui/src/ui/ 或类似组件目录
    const normalized = file.replace(/^\.\//, '');
    const isShared =
      SHARED_MODULE_RE.test(normalized) &&
      !/^ui\/(?:package\.json|package-lock\.json|tsconfig\.json|README\.md|\.oxlintrc\.json)$/.test(
        normalized
      );

    if (isShared) {
      hasSharedModule = true;
    }

    const screenMatch = SCREEN_RE.exec(normalized);
    if (screenMatch) {
      screens.add(screenMatch[1]);
    }
  }

  const webkit = hasInputPath;

  if (hasSharedModule) {
    return {
      all: true,
      grep: '',
      shards: 4,
      webkit,
    };
  }

  if (screens.size === 1) {
    const [screenId] = [...screens];
    return {
      all: false,
      grep: screenId,
      shards: 1,
      webkit,
    };
  }

  if (screens.size > 1) {
    return {
      all: false,
      grep: [...screens].join('|'),
      shards: Math.min(screens.size, 4),
      webkit,
    };
  }

  // 既没有公共模块也没有 screens，例如只改了 docs 或 scripts
  return {
    all: false,
    grep: '',
    shards: 1,
    webkit,
  };
}

/**
 * 从 git 获取变更文件列表
 */
export function getChangedFiles(baseRef, headRef = 'HEAD') {
  if (!baseRef) return [];
  try {
    const stdout = execSync(`git diff --name-only ${baseRef}...${headRef}`, {
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
    });
    return stdout.trim().split('\n').filter(Boolean);
  } catch {
    try {
      const stdout = execSync(`git diff --name-only ${baseRef} ${headRef}`, {
        encoding: 'utf8',
        stdio: ['ignore', 'pipe', 'ignore'],
      });
      return stdout.trim().split('\n').filter(Boolean);
    } catch {
      return [];
    }
  }
}

// 命令行入口
if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const args = process.argv.slice(2);
  let baseRef = '';
  let headRef = 'HEAD';

  for (let i = 0; i < args.length; i++) {
    const arg = args[i];
    if (arg === '--base' && args[i + 1]) {
      baseRef = args[++i];
    } else if (arg.startsWith('--base=')) {
      baseRef = arg.slice(7);
    } else if (arg === '--head' && args[i + 1]) {
      headRef = args[++i];
    } else if (arg.startsWith('--head=')) {
      headRef = arg.slice(7);
    }
  }

  const changed = baseRef ? getChangedFiles(baseRef, headRef) : [];
  const result = computeAffected(changed);
  console.log(JSON.stringify(result));
}
