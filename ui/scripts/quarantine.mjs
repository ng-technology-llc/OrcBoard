#!/usr/bin/env node
import { readFileSync, readdirSync, statSync, existsSync } from 'node:fs';
import { join, resolve, dirname, extname } from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const UI_ROOT = resolve(__dirname, '..');

const QUARANTINE_RE = /@quarantine\s+#?([A-Za-z0-9_-]+)\s+(\d{4}-\d{2}-\d{2})/;
const NQ_RE = /@nq\b/;
const MAX_QUARANTINE_COUNT = 5;

/**
 * 递归收集指定目录下待检查的测试文件
 */
export function collectTestFiles(dir, files = []) {
  if (!existsSync(dir)) return files;
  const entries = readdirSync(dir);
  for (const entry of entries) {
    if (
      entry === 'node_modules' ||
      entry === '.reports' ||
      entry === 'dist' ||
      entry === '.git' ||
      entry === 'scripts'
    ) {
      continue;
    }
    const fullPath = join(dir, entry);
    const stat = statSync(fullPath);
    if (stat.isDirectory()) {
      collectTestFiles(fullPath, files);
    } else {
      const ext = extname(entry);
      if (['.ts', '.tsx', '.js', '.mjs'].includes(ext)) {
        files.push(fullPath);
      }
    }
  }
  return files;
}

/**
 * 执行隔离标记检查
 * @param {object} options
 * @param {string[]} [options.files] 待检查文件路径列表
 * @param {Record<string, string>} [options.contentMap] 内存文件内容映射（用于测试）
 * @param {string} [options.currentDate] 当前日期 (YYYY-MM-DD)
 * @param {number} [options.maxCount] 最大允许隔离数量
 */
export function checkQuarantine({
  files,
  contentMap,
  currentDate = new Date().toISOString().slice(0, 10),
  maxCount = MAX_QUARANTINE_COUNT,
} = {}) {
  const errors = [];
  const quarantined = [];

  const targets = contentMap
    ? Object.keys(contentMap).map((k) => ({ path: k, content: contentMap[k] }))
    : (files || collectTestFiles(UI_ROOT)).map((f) => ({
        path: f,
        content: readFileSync(f, 'utf8'),
      }));

  for (const { path: filePath, content } of targets) {
    const lines = content.split('\n');
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      const match = QUARANTINE_RE.exec(line);
      if (match) {
        const ticket = match[1];
        const expireDate = match[2];
        const lineNum = i + 1;
        const hasNq = NQ_RE.test(line);
        const isExpired = expireDate < currentDate;

        const record = {
          file: filePath,
          line: lineNum,
          ticket,
          expireDate,
          hasNq,
          isExpired,
        };
        quarantined.push(record);

        if (hasNq) {
          errors.push(
            `[NQ_VIOLATION] ${filePath}:${lineNum} 违规隔离：带 @nq 的用例禁止标记 @quarantine (#${ticket})`
          );
        }

        if (isExpired) {
          errors.push(
            `[EXPIRED] ${filePath}:${lineNum} 隔离已过期：到期日 ${expireDate} 早于当前日期 ${currentDate} (#${ticket})`
          );
        }
      }
    }
  }

  if (quarantined.length > maxCount) {
    errors.push(
      `[EXCEED_LIMIT] 隔离用例数量超限：当前有 ${quarantined.length} 个用例处于隔离状态，最大允许 ${maxCount} 个`
    );
  }

  return {
    pass: errors.length === 0,
    errors,
    quarantined,
  };
}

// 命令行直接运行
if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const args = process.argv.slice(2);
  let date = new Date().toISOString().slice(0, 10);
  const customFiles = [];

  for (let i = 0; i < args.length; i++) {
    const arg = args[i];
    if (arg === '--date' && args[i + 1]) {
      date = args[++i];
    } else if (arg.startsWith('--date=')) {
      date = arg.slice(7);
    } else if (!arg.startsWith('-')) {
      customFiles.push(resolve(arg));
    }
  }

  const result = checkQuarantine({
    files: customFiles.length > 0 ? customFiles : undefined,
    currentDate: date,
  });

  if (!result.pass) {
    console.error(`隔离检查未通过，共发现 ${result.errors.length} 处违规：`);
    for (const err of result.errors) {
      console.error(`  - ${err}`);
    }
    process.exit(1);
  } else {
    console.log(
      `隔离检查通过：共扫描 ${result.quarantined.length} 处有效隔离标记，无过期、无超限、无 @nq 违规。`
    );
    process.exit(0);
  }
}
