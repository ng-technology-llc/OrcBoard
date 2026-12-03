// dev 的 push 整套红了，自动开一张 ready-for-agent 单（#1284）。
//
// 工作流（.github/workflows/ci.yml 里的 dev-red 任务）把各份 Playwright 报告下到一个目录，连同 run 链接、
// 这次 push 带进来的提交标题、开着的单一起交给本脚本：
//   - failedCases：只取最终红的用例（重试后才过的、跳过的不算），同一条在两个 project 都红合成一条；
//   - prNumbers：这次 push 带进来的 PR（只认提交标题末尾的 `(#N)`）；
//   - planTickets：红的用例里，没有被开着的单盖住的，合成一张单；一次 run 最多开一张。
//     「盖住」＝开着的单的标题或正文里有一行以这条用例的身份（caseKey）结尾（整行匹配，不是子串）。开出来的单正文里写着身份，下一次就不会再开。
//
// 命令行：node tools/ci-dev-red/dev-red.mjs --reports DIR --run-url URL --commits-file FILE --open-issues-file FILE
//           [--failed-jobs "test,drive"] [--dry-run]
//   --dry-run 只往 stdout 打印 planTickets 的结果（JSON），不碰 GitHub；
//   不带 --dry-run 时用 `gh issue create` 开单（令牌取自环境变量 GH_TOKEN）。
import { spawnSync } from "node:child_process";
import { mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

export const LABEL = "ready-for-agent";
const TITLE_MAX = 120;

// 终端颜色码（ESC [ … m）。
// eslint-disable-next-line no-control-regex
const ANSI_RE = /\u001b\[[0-9;]*m/g;

/** 报错只留第一行，去掉终端颜色码。 */
function firstLine(message) {
  const text = String(message || "").replace(ANSI_RE, "");
  return (text.split("\n").find((line) => line.trim()) || "").trim();
}

/** 一条 test 最终红了（Playwright 记 unexpected：重试用完仍没过；flaky 是重试后过了，不算）。 */
function endedRed(test) {
  if (test.status) return test.status === "unexpected";
  const last = (test.results || []).at(-1);
  return last?.status === "failed" || last?.status === "timedOut";
}

/**
 * Playwright 的 JSON 报告 → 最终没过的用例。
 * @param {object} report
 * @returns {Array<{file: string, title: string, projects: string[], error: string}>}
 */
export function failedCases(report) {
  const byKey = new Map();
  const walk = (suite, file) => {
    const here = suite?.file || file || "";
    for (const spec of suite?.specs || []) {
      for (const test of spec.tests || []) {
        if (!endedRed(test)) continue;
        const entry = { file: spec.file || here, title: spec.title, projects: [], error: "" };
        const key = caseKey(entry);
        if (!byKey.has(key)) byKey.set(key, entry);
        const found = byKey.get(key);
        const project = test.projectName || "";
        if (project && !found.projects.includes(project)) found.projects.push(project);
        if (!found.error) {
          const last = (test.results || []).at(-1);
          found.error = firstLine(last?.error?.message || last?.errors?.[0]?.message);
        }
      }
    }
    for (const child of suite?.suites || []) walk(child, here);
  };
  for (const suite of report?.suites || []) walk(suite, "");
  return [...byKey.values()];
}

/** 提交标题 → PR 号。只认标题末尾的 ASCII 括号 `(#N)`，标题中间提到的单号、全角括号里的都不是这个提交的 PR 号。 */
export function prNumbers(subjects) {
  const out = [];
  for (const subject of subjects || []) {
    const match = /\(#(\d+)\)\s*$/.exec(String(subject));
    if (match && !out.includes(Number(match[1]))) out.push(Number(match[1]));
  }
  return out;
}

/** 一条用例的身份：`文件 › 标题`。 */
export function caseKey(c) {
  return `${c.file} › ${c.title}`;
}

/**
 * 这一行是不是点名了这条用例：整行就是它，或它出现在行尾（前面只有项目符号、冒号、空格这类）。
 * 不用子串：开着的单里写着「a.e2e.ts › 打开工作台 显示简报」时，不能因此盖住「a.e2e.ts › 打开工作台」。
 */
function lineCovers(line, key) {
  const text = line.trim();
  if (!text.endsWith(key)) return false;
  const before = text.slice(0, text.length - key.length);
  return before === "" || /[\s：:\-*>]$/.test(before);
}

const jobKey = (job) => `CI 任务「${job.name}」没过`;

/**
 * @param {{cases: Array, failedJobs?: Array<{name: string}>, openIssues?: Array<{number: number, title?: string, body?: string}>,
 *   runUrl: string, prs?: number[]}} input
 * @returns {{create: Array<{title: string, body: string, labels: string[]}>, skipped: Array<{key: string, issue: number}>}}
 */
export function planTickets({ cases = [], failedJobs = [], openIssues = [], runUrl = "", prs = [] }) {
  const items = [
    ...cases.map((c) => ({ key: caseKey(c), line: `- ${caseKey(c)}${c.error ? `\n  - 报错：${c.error}` : ""}`, case: c })),
    ...failedJobs.map((job) => ({ key: jobKey(job), line: `- ${jobKey(job)}`, job })),
  ];
  const covered = (key) =>
    openIssues.find((issue) => `${issue.title || ""}\n${issue.body || ""}`.split("\n").some((line) => lineCovers(line, key)));
  const skipped = [];
  const fresh = [];
  for (const item of items) {
    const issue = covered(item.key);
    if (issue) skipped.push({ key: item.key, issue: issue.number });
    else fresh.push(item);
  }
  if (!fresh.length) return { create: [], skipped };

  const freshCases = fresh.filter((item) => item.case);
  const freshJobs = fresh.filter((item) => item.job);
  const first = freshCases[0]?.case.title || freshJobs[0]?.job.name || "";
  const more = fresh.length > 1 ? `等 ${fresh.length} 项` : "";
  let title = `dev 整套红：${first}${more}`;
  if (title.length > TITLE_MAX) title = `${title.slice(0, TITLE_MAX - 1)}…`;

  const sections = ["风险：普通", "", "dev 的 push 整套 CI 红了（自动开单）。"];
  if (freshCases.length) sections.push("", "## 红的用例", "", ...freshCases.map((item) => item.line));
  if (freshJobs.length) sections.push("", "## 红的任务", "", ...freshJobs.map((item) => item.line));
  sections.push("", "## 这次 push 带进来的 PR", "", prs.length ? prs.map((pr) => `#${pr}`).join("、") : "（提交标题里没有带 PR 号的）");
  sections.push("", "## run", "", runUrl || "（没有链接）");
  sections.push(
    "",
    "## 要做的",
    "",
    "先用 run 日志和上面的 PR 查清红的原因（是哪个 PR 带进来的、还是偶发），再按原因修；原因没查清不开修复单。",
    "",
    "## 验收",
    "",
    "上面的用例在 dev 上转绿。",
  );
  return { create: [{ title, body: `${sections.join("\n")}\n`, labels: [LABEL] }], skipped };
}

// ---- 命令行 ----

/** 目录下递归找所有叫 playwright.json 的文件（旁边的 vitest.json 等不读）。 */
function findReports(dir) {
  const out = [];
  const walk = (current) => {
    let entries;
    try {
      entries = readdirSync(current, { withFileTypes: true });
    } catch {
      return;
    }
    for (const entry of entries) {
      const full = join(current, entry.name);
      if (entry.isDirectory()) walk(full);
      else if (entry.name === "playwright.json") out.push(full);
    }
  };
  walk(dir);
  return out.sort();
}

function readJsonOr(path, fallback) {
  try {
    return JSON.parse(readFileSync(path, "utf8"));
  } catch {
    return fallback;
  }
}

function readSubjects(path) {
  let text = "";
  try {
    text = readFileSync(path, "utf8");
  } catch {
    return [];
  }
  if (text.trimStart().startsWith("[")) {
    try {
      return JSON.parse(text).map(String);
    } catch {
      // 当成逐行的标题读
    }
  }
  return text.split("\n").filter((line) => line.trim());
}

/** 各份报告合起来：同一条用例（在不同份里）只算一次，projects 并起来。 */
function casesFromReports(dir) {
  const byKey = new Map();
  for (const file of findReports(dir)) {
    const report = readJsonOr(file, null);
    if (!report) continue;
    for (const c of failedCases(report)) {
      const key = caseKey(c);
      const seen = byKey.get(key);
      if (!seen) byKey.set(key, c);
      else seen.projects = [...new Set([...seen.projects, ...c.projects])];
    }
  }
  return [...byKey.values()];
}

function parseArgs(argv) {
  const opts = { dryRun: false, reports: "", runUrl: "", commitsFile: "", openIssuesFile: "", failedJobs: "" };
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === "--dry-run") opts.dryRun = true;
    else if (arg === "--reports") opts.reports = argv[++i];
    else if (arg === "--run-url") opts.runUrl = argv[++i];
    else if (arg === "--commits-file") opts.commitsFile = argv[++i];
    else if (arg === "--open-issues-file") opts.openIssuesFile = argv[++i];
    else if (arg === "--failed-jobs") opts.failedJobs = argv[++i] || "";
    else throw new Error(`未知参数 ${arg}`);
  }
  return opts;
}

function createIssue(ticket) {
  const dir = mkdtempSync(join(tmpdir(), "dev-red-ticket-"));
  try {
    const bodyFile = join(dir, "body.md");
    writeFileSync(bodyFile, ticket.body);
    const result = spawnSync(
      "gh",
      ["issue", "create", "--title", ticket.title, "--body-file", bodyFile, ...ticket.labels.flatMap((label) => ["--label", label])],
      { encoding: "utf8" },
    );
    if (result.error) throw result.error;
    if (result.status !== 0) throw new Error(`gh issue create 失败（退出码 ${result.status}）：${result.stderr}`);
    return result.stdout.trim();
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

export function main(argv) {
  const opts = parseArgs(argv);
  const plan = planTickets({
    cases: opts.reports ? casesFromReports(opts.reports) : [],
    failedJobs: opts.failedJobs
      .split(",")
      .map((name) => name.trim())
      .filter(Boolean)
      .map((name) => ({ name })),
    openIssues: opts.openIssuesFile ? readJsonOr(opts.openIssuesFile, []) : [],
    runUrl: opts.runUrl,
    prs: prNumbers(opts.commitsFile ? readSubjects(opts.commitsFile) : []),
  });
  if (opts.dryRun) {
    console.log(JSON.stringify(plan));
    return;
  }
  for (const skip of plan.skipped) console.log(`已有单 #${skip.issue} 盖住：${skip.key}`);
  if (!plan.create.length) console.log("没有需要新开的单。");
  for (const ticket of plan.create) console.log(`开单：${createIssue(ticket)}`);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    main(process.argv.slice(2));
  } catch (error) {
    console.error(`dev-red: ${error?.message || error}`);
    process.exit(2);
  }
}
