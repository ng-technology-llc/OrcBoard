#!/usr/bin/env node
/**
 * 把「重试后才过」（flaky）的用例列出来。CI 保留 retries: 1，一次重试就过的用例本来不会出现在任何红灯里，
 * 这里把它们单独列成清单，免得不稳定的用例一直藏着。
 *
 * 两种用法：
 * - 当 Playwright reporter 用（playwright.config.ts 里挂着）：跑完在终端打印清单，
 *   有 GITHUB_STEP_SUMMARY 时同时追加到作业摘要；没有 flaky 时什么都不打。
 * - 命令行读 json 报告：`node scripts/flaky-report.mjs [.reports/playwright.json]`，打印清单；
 *   有 flaky 时退出码仍是 0（只列清单，不拦合入）。
 */
import { appendFileSync, readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

/** 清单里的一行 */
export function formatFlaky(entry) {
  return `- [${entry.project}] ${entry.title}（第 ${entry.retry + 1} 次才过，文件 ${entry.file}）`;
}

export function renderFlaky(entries) {
  if (entries.length === 0) return '';
  const lines = entries.map(formatFlaky);
  return `重试后才过的用例（flaky，共 ${entries.length} 条）：\n${lines.join('\n')}\n`;
}

/** 从 Playwright 的 json 报告里取出 flaky 用例（报告里 status 为 'flaky'） */
export function flakyFromJson(report) {
  const out = [];
  const walk = (suite, titles) => {
    const here = suite.title ? [...titles, suite.title] : titles;
    for (const spec of suite.specs ?? []) {
      for (const test of spec.tests ?? []) {
        if (test.status !== 'flaky') continue;
        const passed = (test.results ?? []).find((r) => r.status === 'passed');
        out.push({
          project: test.projectName ?? '',
          title: [...here, spec.title].join(' › '),
          file: spec.file ?? suite.file ?? '',
          retry: passed?.retry ?? 1,
        });
      }
    }
    for (const child of suite.suites ?? []) walk(child, here);
  };
  for (const suite of report.suites ?? []) walk(suite, []);
  return out;
}

/** Playwright reporter：只收集、只打印，不影响别的 reporter */
export default class FlakyReporter {
  constructor() {
    this.entries = [];
  }

  printsToStdio() {
    return false;
  }

  onTestEnd(test, result) {
    if (result.status !== 'passed' || result.retry === 0) return;
    this.entries.push({
      project: test.parent.project()?.name ?? '',
      title: test.titlePath().filter(Boolean).slice(2).join(' › '),
      file: test.location.file,
      retry: result.retry,
    });
  }

  onEnd() {
    const text = renderFlaky(this.entries);
    if (!text) return;
    process.stdout.write(`\n${text}`);
    const summary = process.env.GITHUB_STEP_SUMMARY;
    if (summary) appendFileSync(summary, `\n### ${text}`);
  }
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const file = process.argv[2] ?? '.reports/playwright.json';
  const text = renderFlaky(flakyFromJson(JSON.parse(readFileSync(file, 'utf8'))));
  process.stdout.write(text || '没有重试后才过的用例。\n');
}
