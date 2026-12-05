// 一次算出这一轮 CI 各任务有没有活（#2722，计划 #2720 的 T2），供工作流决定起哪几台测试机。
//
//   node tools/ci-jobs.mjs
//
// 读与 drive-shard 同一组环境变量（EVENT、BASE_REF、HEAD_REF、FULL、REF_NAME、REPORT_RUN、GITHUB_*），
// 结果以 `名字=值` 逐行追加进 $GITHUB_OUTPUT，没有这个变量就打印：
//   shards              0 到 4；拿不准时为空（不核对份数）
//   drive_1 … drive_4   第 i 份有没有活
//   lead、idle
//
// 规则不写在这里：份数、领队、闲置取 tools/ci-plan.mjs 的计划，测过没有问 tools/ci-tested-tree.mjs。
// 拿不准一律照跑：哪一步出错，它决定的那几项就写 true，打印原因，仍然退出 0。
import { spawnSync } from "node:child_process";
import { appendFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { MAX_SHARDS, parseNameStatus } from "./ci-plan.mjs";
import { verifiedOnPullRequest } from "./ci-tested-tree.mjs";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const MAX_BUFFER = 64 * 1024 * 1024;
const env = process.env;
const event = env.EVENT || "";
const repo = env.GITHUB_REPOSITORY || "";
const token = env.GITHUB_TOKEN || "";
const apiUrl = env.GITHUB_API_URL || "https://api.github.com";

// 日志行都带前缀：没有 $GITHUB_OUTPUT 时结果也打印到标准输出，不能和 `名字=值` 混在一起。
const log = (text) => console.log(`ci-jobs: ${String(text).trim().replace(/\s*\n\s*/g, " / ")}`);
const why = (error) => error?.message || error;

function run(name, command, args, options = {}) {
  const result = spawnSync(command, args, { cwd: ROOT, encoding: "utf8", maxBuffer: MAX_BUFFER, ...options });
  if (result.error) throw new Error(`${name} 失败：${result.error.message}`);
  if (result.status !== 0) throw new Error(`${name} 失败（退出码 ${result.status}）：${result.stderr || ""}`);
  return result.stdout;
}

// ci-plan 自己的 git() 把失败当成空输出，会算成「没有改动」。这里的失败一律抛出。
const git = (args, options) => run(`git ${args.join(" ")}`, "git", ["--no-pager", ...args], options);

/** 起 ci-plan 的命令行，拿整份计划。份号不传：real 只在第 1 份里算，答案不能随份号变。 */
function ciPlan(args, { drop = [], input } = {}) {
  const planEnv = { ...env };
  for (const name of ["SHARD", "SHARD_INDEX", "TOTAL_SHARDS", ...drop]) delete planEnv[name];
  const text = run("ci-plan", process.execPath, [join(ROOT, "tools/ci-plan.mjs"), ...args], { env: planEnv, input });
  const plan = JSON.parse(text);
  if (!plan || typeof plan !== "object") throw new Error("ci-plan 没有给出计划");
  return plan;
}

/** 先把 ci-plan 要用的几条 git 各跑一遍：有一条失败，它算出来的计划就不可信。 */
function checkGitForPlan() {
  git(["ls-files", "ui"]);
  if (event !== "pull_request") return;
  const parents = git(["rev-list", "--parents", "-n", "1", "HEAD"]).trim().split(/\s+/).slice(1);
  if (parents.length !== 2) throw new Error("git：PR 的 HEAD 不是合并提交，说不准改动从哪里算起");
  const changed = parseNameStatus(git(["diff", "--name-status", "--no-renames", parents[0], "HEAD"]));
  // 改动前就有的 ui/src 文件，ci-plan 会解出改动前的树看懒加载切分（baseChunkingPaths），解不出时也当成没有。
  if (changed.some((file) => file.status !== "A" && file.path.startsWith("ui/src/"))) {
    git(["archive", parents[0], "ui/src"], { stdio: ["ignore", "ignore", "pipe"] });
  }
}

/** 这一轮的计划，和分片的算法一样。算不出来时为 null。 */
function readPlan() {
  try {
    checkGitForPlan();
    return ciPlan([]);
  } catch (error) {
    log(`计划算不出来，各份和 idle 照跑：${why(error)}`);
    return null;
  }
}

/** 份数；说不准时为空串。 */
async function countShards(plan) {
  try {
    const { run: needed, shards } = plan.playwright || {};
    if (typeof needed !== "boolean") throw new Error("计划里没有 playwright.run");
    if (!needed) return "0";
    if (!Number.isInteger(shards) || shards < 1 || shards > MAX_SHARDS) {
      throw new Error(`计划里的 playwright.shards 不是 1 到 ${MAX_SHARDS}：${shards}`);
    }
    if (!plan.mode) throw new Error("计划里没有 mode");
    if (plan.mode === "main-push") {
      // 合入的树已在 PR 上整套测过就不再跑（#666）；只认 full 模式的记录（#1712）。
      const sha = git(["rev-parse", "HEAD"]).trim();
      const tree = git(["rev-parse", "HEAD^{tree}"]).trim();
      const proof = await verifiedOnPullRequest({ sha, tree, repo, token, apiUrl, needMode: "full" });
      log(proof.reason);
      if (proof.verified) return "0";
    }
    return String(shards);
  } catch (error) {
    log(`说不准要几份，各份照跑：${why(error)}`);
    return "";
  }
}

function needsIdle(plan) {
  if (!plan) return true;
  if (typeof plan.idle?.run === "boolean") return plan.idle.run;
  log("计划里没有 idle.run，idle 照跑");
  return true;
}

/** 和 ci.yml 里 lead-slow 的 decide 步骤同一算法：PR 上只给 ci-plan 传 EVENT，上线请求也只看改动。 */
function needsLead() {
  if (event === "push" && (env.REF_NAME === "dev" || env.REF_NAME === "ui-a")) return false;
  if (event !== "pull_request") return true;
  try {
    const input = git(["diff", "--name-only", "HEAD^1", "HEAD"]);
    const python = ciPlan(["--files-stdin"], { drop: ["BASE_REF", "HEAD_REF", "FULL", "REF_NAME"], input }).python;
    if (typeof python?.leadSlow === "boolean") return python.leadSlow;
    const scope = python?.scope;
    if (!scope) throw new Error("计划里没有 python.scope");
    return scope === "lead" || scope === "all";
  } catch (error) {
    log(`说不准要不要跑领队测试，照跑：${why(error)}`);
    return true;
  }
}

async function decide() {
  // 演练开单（report_run 有值）：什么都不跑，只留给 dev-red 用。
  if (env.REPORT_RUN) return { shards: "0", lead: false, idle: false };
  const plan = readPlan();
  return {
    shards: plan ? await countShards(plan) : "",
    lead: needsLead(),
    idle: needsIdle(plan),
  };
}

const { shards, lead, idle } = await decide();
const lines = [`shards=${shards}`];
for (let index = 1; index <= MAX_SHARDS; index++) {
  lines.push(`drive_${index}=${shards === "" || index <= Number(shards)}`);
}
lines.push(`lead=${lead}`, `idle=${idle}`);

// 全部算完才一次写出，不写半份。
if (env.GITHUB_OUTPUT) {
  appendFileSync(env.GITHUB_OUTPUT, `${lines.join("\n")}\n`);
  log(lines.join("，"));
} else {
  console.log(lines.join("\n"));
}
