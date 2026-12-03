#!/usr/bin/env node
import { readFileSync, existsSync } from 'node:fs';
import { resolve, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const UI_ROOT = resolve(__dirname, '..');

/**
 * 比对实际性能数据与预算配置
 * @param {Record<string, number>} budget 预算配置（各指标上限）
 * @param {Record<string, number>} metrics 实际测量指标
 * @returns {{ pass: boolean, violations: string[] }}
 */
export function checkBudget(budget, metrics) {
  const violations = [];
  if (!budget || !metrics) {
    return { pass: true, violations };
  }

  for (const [key, limit] of Object.entries(budget)) {
    if (typeof limit !== 'number') continue;
    const actual = metrics[key];
    if (typeof actual === 'number' && actual > limit) {
      violations.push(
        `指标 [${key}] 超出预算：上限 ${limit}，实际测量值为 ${actual}`
      );
    }
  }

  return {
    pass: violations.length === 0,
    violations,
  };
}

// 命令行执行
if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const args = process.argv.slice(2);
  let budgetPath = resolve(UI_ROOT, 'perf-budget.json');
  let reportPath = resolve(UI_ROOT, '.reports/perf.json');

  for (let i = 0; i < args.length; i++) {
    const arg = args[i];
    if (arg === '--budget' && args[i + 1]) {
      budgetPath = resolve(args[++i]);
    } else if (arg.startsWith('--budget=')) {
      budgetPath = resolve(arg.slice(9));
    } else if (arg === '--report' && args[i + 1]) {
      reportPath = resolve(args[++i]);
    } else if (arg.startsWith('--report=')) {
      reportPath = resolve(arg.slice(9));
    }
  }

  if (!existsSync(budgetPath)) {
    console.log(`性能预算配置 ${budgetPath} 不存在，跳过性能预算检查。`);
    process.exit(0);
  }

  let budgetConfig = null;
  try {
    budgetConfig = JSON.parse(readFileSync(budgetPath, 'utf8'));
  } catch (err) {
    console.error(`读取性能预算文件失败: ${err.message}`);
    process.exit(1);
  }

  if (!existsSync(reportPath)) {
    console.log(`未找到性能实测报告 ${reportPath}，跳过指标比对。`);
    process.exit(0);
  }

  let metrics = null;
  try {
    metrics = JSON.parse(readFileSync(reportPath, 'utf8'));
  } catch (err) {
    console.error(`读取性能实测报告失败: ${err.message}`);
    process.exit(1);
  }

  const { pass, violations } = checkBudget(budgetConfig, metrics);

  if (!pass) {
    console.error(`性能预算检查失败，共 ${violations.length} 项指标超标：`);
    for (const v of violations) {
      console.error(`  - ${v}`);
    }
    process.exit(1);
  }

  console.log('性能预算检查通过：所有测量指标均在预算范围内。');
  process.exit(0);
}
