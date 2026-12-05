// CI 按改动挑检查（#1141、#1158）：PR 只跑受影响的；浏览器整套只在发布 PR（release/dev→main）和每日定时运行上跑（#2313）。
// 原则：只有确定无关才跳过，拿不准一律多跑。
// 工作流里的 test 任务（tools/check.sh）和 drive 份都从这里取决定，规则只写这一处。
import { spawnSync } from "node:child_process";
import { existsSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, posix, relative, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { realpathSync } from "node:fs";
import { computeAffected } from "../ui/scripts/affected.mjs";

export const MAX_SHARDS = 4;

// Python 全量：PR 的改动不是「全部在 ui/ 下」就一律跑（tests/ 里有读 install.sh、orcboard、
// .githooks、.github、config/、static/、index.html、docs/、AGENTS.md、README.md 的测试）。
// 改动全在 ui/ 下时，只有下面这些才跑：
//   - Python 相关文件（ui/ 下的 .py 也算）；
//   - tests/ 读到的 ui/ 路径：
//       ui/public/ 全部        tests/test_ui_shell_checks.py（清单与图标）
//       ui/src/ 下的源码        tests/test_ui_shell_checks.py（每个 POST 都带 JSON 头；跳过 .test/.e2e/.d、support、harness、demo、fixture）
//       ui/acceptance/scenes/  tests/test_board_schema_lead.py（每个场景过 lead 格式说明）
// tests/ 新增读 ui/ 的测试时，同步改这里。
const PYTHON_RE = /\.py$|^tests\/|^tools\/|^docs\/contract\//;
const UI_READ_BY_TESTS_RES = [/^ui\/public\//, /^ui\/acceptance\/scenes\//];
const UI_SRC_SOURCE_RE = /^ui\/src\/(?:.*\/)?[^/]*\.ts[^/]*$/;
const UI_SRC_SKIPPED_RE = /\.(?:test|e2e|d)\.tsx?$|support|harness|demo|fixture/;
const readByPythonTests = (path) =>
  UI_READ_BY_TESTS_RES.some((re) => re.test(path)) ||
  (UI_SRC_SOURCE_RE.test(path) && !UI_SRC_SKIPPED_RE.test(path.slice("ui/src/".length)));

// 真正全局的文件：改了就退回整套 chrome（#1284 之前 ui/src/{ui,app,api,model,define,parts,cards}/ 也在这里，
// 现在这些改按引用关系挑，见下面的 referencedUnits）。
const GLOBAL_RES = [
  /^ui\/e2e\/support\//,
  /^ui\/package[^/]*$/,
  /^ui\/playwright\.config\.ts$/,
  /^ui\/vite\.config\.[^/]+$/,
];

// ui/src 下的文件：算出它的「模块目录」。画面、弹层、卡片、部件各占一级子目录（ui/src/parts/messages/），
// 其余只有 app、api、model、ui、define 按顶层目录算（ui/src/api/）；styles、actions 等没归类的退回整套。
const SRC_PREFIX = "ui/src/";
// 直接放在 screens/、overlays/、cards/、parts/ 根下的文件（如 cards/registry.ts）、放在 ui/src 根下的文件没有模块目录，
// 改了它们按未归类处理，退回整套。
const UNIT_RE = /^ui\/src\/(?:(?:screens|overlays|cards|parts)\/[^/]+\/|(?:app|api|model|ui|define)\/)/;
const unitOf = (path) => UNIT_RE.exec(path)?.[0] || "";
// 这些目录下的改动（以前算「共用」）要另带一小套冒烟：引用关系是静态分析，冒烟兜住它看不见的那部分。
const SMOKE_TRIGGER_RE = /^ui\/src\/(?:ui|app|api|model|define|parts|cards)\//;

// 模块目录：改动文件所在的这一层，跑该目录下的 e2e，外加 ui/e2e/ 下的跨画面用例。
const SCREEN_RE = /^ui\/src\/screens\/([^/]+)\//;

// 没归进上面两类、但会影响页面运行的文件，保守地退回整套。
const RUNTIME_RE = /^ui\/(?:src\/|e2e\/|index\.html$|public\/)/;

// 要不要 webkit-390 的规则照旧（#851 以来的输入相关路径）。
const INPUT_RE =
  /^(ui\/src\/parts\/compose\/|ui\/src\/cards\/ask\/|ui\/src\/ui\/focus\.ts|ui\/src\/ui\/breakpoints\.ts|ui\/src\/api\/drafts\.ts|ui\/e2e\/support\/ime\.ts|ui\/e2e\/support\/keyboard\.ts|ui\/src\/screens\/workbench-probe\/|ui\/src\/screens\/workbench\/conversation\/|ui\/src\/screens\/workbench\/phone\/|ui\/e2e\/inputs\.e2e\.ts)/;

const isE2e = (path) => path.endsWith(".e2e.ts");
// 性能预算（#1393）不进 drive：它量的是 PERF_BASE_URL 指向的已构建页面，drive 没有设它，量的是 vite 开发服务器（假超出）。
// 由 perf.yml 单独设 PERF_BASE_URL 跑。整套、PR、主干推送、手动运行都不挑它。
const BUDGET_E2E = "ui/e2e/budget.e2e.ts";
// chrome 和 webkit-390 两个 project 都不跑 real 用例（见 ui/playwright.config.ts 的 testIgnore）。
const isReal = (path) => path.includes("/real/") || path.endsWith("/real.e2e.ts");
const inUi = (path) => path.slice("ui/".length);

// 真后台（real project）用到的路径：这些变了就要把 real 跑一遍（#1206，规则取自 #950）。
// real 的用例真的起 server.py、真的发字，一条要十几秒，所以不是每次都跑。
const REAL_DEPS_RES = [
  /^ui\/e2e\/real\//, // 真后台自己的用例与帮手
  /^ui\/e2e\/support\//, // real/support.ts 借用 fixtures.ts 的合约校验器与 perf.ts
  /^ui\/scripts\/fixture-instance\.sh$/, // 起夹具实例的脚本
  /^ui\/playwright\.config\.ts$/, // real project 登记在里
  // 会改变构建产物或入口的路径：real 起真后台、真构建，只有它能发现「构建出来的页面打不开」（#1291，#1244 就是这样漏掉的）
  /^ui\/src\/app\//, // 路由、懒加载、入口
  /^ui\/vite\.config\.[^/]+$/, // 构建配置
  /^ui\/index\.html$/, // 构建入口页
  /^web\/ui_dist\.py$/, // Python 后台出静态文件
  /^web\/handler\.py$/, // /assets/ 出文件的那段
  /^tools\/rec-bin\//, // 记录型假 herdr
  /^tests\/fixtures\/e2e\//, // 夹具世界
  /^docs\/contract\/(?:schemas|samples)\//, // 用例逐份核对的格式说明与真实样本
];

// 按引用关系补充（#1284）：REAL_DEPS_RES 只列得出固定的路径；懒加载的切分点散在 ui/src 各处
// （例如 parts/messages 里按需加载 marked，#1244），所以改了自己带 import()／import.meta.glob 的文件、
// 或改了被它们懒加载的那一块，也要跑真后台。
// 切分点要看改动前的样子：把 import() 改回静态引入、删掉被懒加载的画面入口，改动后的文件上已经没有切分写法，
// 但产物的切分变了。baseChunking 是调用者（命令行）用改动前的树算出来的路径清单，见 baseChunkingPaths。
const touchesBuild = (file, baseChunking = new Set()) =>
  REAL_DEPS_RES.some((re) => re.test(file.path)) ||
  (/^ui\/src\//.test(file.path) &&
    !isE2e(file.path) &&
    ((file.status !== "D" && changesChunking(file.path)) || baseChunking.has(file.path)));

// real 不拆份：只有 4 个用例文件、每个文件都要起一个真实例，整个 project 只在一份里按 1/1 跑一次。
export const REAL_SHARD_INDEX = 1;

// 一份 drive 里所有 Playwright 命令加起来的总时限（#1267）。ci.yml 里 drive 份的上限是 40 分钟，
// 超过 36 分钟就停，让卡住的那一份早点红，留下报告和卡住的用例名，而不是被 GitHub 整份掐掉。
// 36 分钟是按实测放宽的：同一轮里正常跑完的分片用时从 11 到 25 分钟不等（#1277），不能把它们也判红。
// 时限从 Run Playwright 这一步开始算，含装依赖和 Chrome（它们也吃 job 的 40 分钟）。
// 只在 CI 上生效：工作流设了 DRIVE_BUDGET_START_MS 才启用，本机不设，行为照旧。
export const DRIVE_BUDGET_MS = 36 * 60 * 1000;
// 剩下的时间少于这个数，这一段不开跑，直接判红（起一趟 Playwright 只够它启动，没有结论）。
export const MIN_SEGMENT_MS = 30 * 1000;

/** 这一份还剩多少毫秒（可以是负数）。 */
export function budgetLeft(startMs, nowMs) {
  return DRIVE_BUDGET_MS - (nowMs - startMs);
}

function normalizeChanged(changed) {
  return (changed || [])
    .map((item) => (typeof item === "string" ? { status: "M", path: item } : item))
    .filter((item) => item && item.path);
}

// 上线 PR：领队把上线的源分支改成了 release（#1711），所以 release→main 也判整套；dev→main 照旧。
function isFullRun({ event, full, baseRef, headRef }) {
  if (full === true || full === "true" || full === "1") return true;
  if (event === "schedule") return true;
  if (headRef === "release" && baseRef === "main") return true;
  return Boolean(headRef && baseRef && headRef.includes("dev") && baseRef.includes("main"));
}

// 领队技能（#1359）：tests/lead 约 6 万行，只在改动碰到领队的那几处时才跑。
//   scope 决定 tools/check.sh 跑哪一组 Python 测试：
//   - "lead"：只改了领队的文件（技能、领队测试），只跑领队那一组；
//   - "all"：改了合约（docs/contract/、tools/contract_check.py）、改了共用的测试工具或底座（tests/support/、tests/__init__.py、tests/_*.py、orc/），或领队的文件和别的文件混在一起：两组都跑；
//   - "without-lead"：其余 PR 照常决定跑不跑 Python，跑的时候不带 tests/lead；
//   - "none"：不跑 Python。
// 领队脚本的分层基线（tools/layers_baseline/skills/lead/）跟着脚本一起改，也算领队的文件。
const LEAD_RES = [/^skills\/lead\//, /^tests\/lead\//, /^tools\/layers_baseline\/skills\/lead\//];
const CONTRACT_RES = [/^docs\/contract\//, /^tools\/contract_check\.py$/];
const SHARED_RES = [/^tests\/support\//, /^tests\/__init__\.py$/, /^tests\/_[^/]*\.py$/, /^orc\//];
const isLeadFile = (file) => LEAD_RES.some((re) => re.test(file.path));

function planPython(mode, files) {
  if (mode !== "pr") return { run: true, scope: "all", reason: "不是 PR，Python 全量" };
  // 取不到改动文件时不敢跳过。
  if (!files.length) return { run: true, scope: "all", reason: "没取到改动文件，Python 全量" };
  if (files.some((file) => CONTRACT_RES.some((re) => re.test(file.path)))) {
    return { run: true, scope: "all", reason: "改了合约，领队和看板两组 Python 都跑" };
  }
  if (files.some((file) => SHARED_RES.some((re) => re.test(file.path)))) {
    return { run: true, scope: "all", reason: "改了领队和看板共用的测试工具或底座，两组 Python 都跑" };
  }
  const leadCount = files.filter(isLeadFile).length;
  if (leadCount === files.length) return { run: true, scope: "lead", reason: "只改了领队技能，只跑领队那组 Python" };
  if (leadCount) return { run: true, scope: "all", reason: "领队技能和别的文件一起改，Python 全量" };
  const plain = planPlainPython(files);
  return { ...plain, scope: plain.run ? "without-lead" : "none" };
}

//   leadSlow 决定整组 tests/lead 要不要跑（CI 的 lead-slow 任务）：scope 为 all 时跑；scope 为 lead 时，只有改动
//   全在下面这份名单里才不跑。名单只收没有专门单测读取的流程说明和任务书；别的 .md、新增的 .md 一律照跑。
//   不跑整组时，tools/check.sh 仍在 test 任务里跑扫全仓 .md 的 tests/lead/test_lead_test_rules.py。
//   tests/lead 新增读下面某一份的测试时，把它从这里去掉。
const LEAD_SLOW_SKIP_DOCS = new Set([
  "skills/lead/MANUAL-RELAY.md",
  "skills/lead/REQUESTS.md",
  "skills/lead/briefs/plan.md",
  "skills/lead/briefs/plan-review.md",
  "skills/lead/briefs/research.md",
  "skills/lead/briefs/prod-evidence.md",
  "skills/lead/briefs/merge-main.md",
]);

function needsLeadSlow(files, scope) {
  if (scope !== "lead") return scope === "all";
  return !(files.length > 0 && files.every((file) => LEAD_SLOW_SKIP_DOCS.has(file.path)));
}

function planPlainPython(files) {
  if (files.some((file) => PYTHON_RE.test(file.path))) return { run: true, reason: "改了 Python 相关文件" };
  if (files.some((file) => !file.path.startsWith("ui/"))) return { run: true, reason: "改了 ui/ 以外的文件，Python 全量" };
  if (files.some((file) => readByPythonTests(file.path))) return { run: true, reason: "改了 tests/ 会读到的 ui/ 文件，Python 全量" };
  return { run: false, reason: "本 PR 没改 Python，跳过" };
}

const DOC_ONLY_RE = /\.(?:md|txt|scratch)$/i;
// 分层基线是 .txt，但它是 tools/check_layers.py 的输入，不算文档（同 tools/check_fast_runner.py）。
const isDocOnlyFile = (file) =>
  DOC_ONLY_RE.test(file.path) &&
  !file.path.startsWith("ui/") &&
  !file.path.startsWith("docs/contract/") &&
  !file.path.startsWith("tools/layers_baseline/");

// #2702：后台闲置上限检查（ci.yml 的 idle 任务）。
// PR 改了后台 Python（python.scope 为 without-lead 或 all）或 ui/ 时跑；只改领队技能、只改文档时不跑；
// push 到 main、定时和手动运行一律跑；push 到 dev/ui-a 不跑（同 lead-slow 的 #1709 理由）。
// 夹具世界（tests/fixtures/e2e/）不在时没法热身，不跑（#2825）。
function planIdle({ mode, files, python, fixtureWorld }) {
  if (!fixtureWorld) {
    return { run: false, reason: "没有夹具世界 tests/fixtures/e2e/，跳过 idle" };
  }
  if (mode === "dev-push") {
    return { run: false, reason: "dev/ui-a 的 push 不跑 idle（#1709 同理）" };
  }
  if (mode !== "pr") {
    return { run: true, reason: "非 PR（主干推送、定时、手动或整套），跑 idle" };
  }
  if (!files.length) {
    return { run: true, reason: "没取到改动文件，跑 idle" };
  }
  if (files.every(isDocOnlyFile)) {
    return { run: false, reason: "PR 只改了文档，跳过 idle" };
  }
  if (python.scope === "without-lead" || python.scope === "all") {
    return { run: true, reason: `PR 的 python.scope 为 ${python.scope}，跑 idle` };
  }
  if (files.some((file) => file.path.startsWith("ui/"))) {
    return { run: true, reason: "PR 改了 ui/，跑 idle" };
  }
  return { run: false, reason: `PR 只改了 ${python.scope === "lead" ? "领队技能" : "无关文件"}，跳过 idle` };
}

function wholeDrive(mode, maxShards, allFiles, changedE2e, webkit) {
  let projects;
  let retries;
  if (mode === "full") {
    // 真后台（real）不在这份里：它不拆份，由 realPlan 单独排在第 1 份的最后（#1206）。
    projects = ["chrome", "webkit-390"];
    retries = 0;
  } else {
    projects = webkit ? ["chrome", "webkit-390"] : ["chrome"];
    retries = 1;
  }
  const runs = [];
  if (changedE2e.length) {
    runs.push({ files: changedE2e, repeat: 3, retries: 0 });
    const others = allFiles.filter((file) => !changedE2e.includes(file));
    if (others.length) runs.push({ files: others, repeat: 1, retries });
  } else {
    // 整套：点名全部文件（不再用「空＝全部」），这样才能按用时分到各份（#1285）。
    runs.push({ files: allFiles, repeat: 1, retries });
  }
  return { run: true, all: true, projects, shards: maxShards, runs };
}

/**
 * 真后台（real project）这一轮跑不跑、在哪一份跑。
 *
 * 什么时候跑：
 * - 整套（定时、手动 full、release/dev→main 的发布 PR）：跑（#950：每晚整套跑）；dev 和 ui-a 的 push 不跑（#2313）；
 * - PR：只有改到 real 用到的路径才跑（列表在 REAL_DEPS_RES）。
 *
 * - 一个真后台用例都没有：不跑（#2825）。有用例却没跑起来仍判红，见 main 里的 --run。
 *
 * 分份：real 的用例每个文件都要起一个真的夹具实例（还带一次 ui-build），
 * 所以不拆份——整个 project 只在第 1 份里按 1/1 跑一次，其余份拿到空命令、不重复跑。
 * 用 1/1 而不是跟着这一份的 1/4：`--shard=1/4` 只会挑走四分之一用例，剩下的静默不跑。
 *
 * 连跑几遍（#2723）：
 * - 只改了用例：改到的文件一条命令连跑 3 遍、零重试，其余文件另一条命令跑 1 遍；
 * - 改到真后台的帮手（isReal 为真、但不是 *.e2e.ts，删掉也算）：说不准影响哪条，整组连跑 3 遍、零重试；
 * - 都没改：整组 1 遍。
 */
function planReal({ mode, files, shardIndex, allReal, baseChunking = new Set() }) {
  if (!allReal.length) return { run: false, reason: "仓库里没有真后台用例，跳过 real", commands: [] };
  const touches = (file) => touchesBuild(file, baseChunking);
  const shouldRun = mode !== "dev-push" && (mode === "full" || files.some(touches));
  if (!shouldRun) {
    return {
      run: false,
      reason:
        mode === "dev-push"
          ? "dev 的 push 不跑 real（#2313）"
          : mode === "pr"
            ? "本 PR 没改到真后台用到的路径，跳过 real"
            : "这次运行不跑 real",
      commands: [],
    };
  }
  if (shardIndex !== REAL_SHARD_INDEX) {
    return { run: true, reason: `real 不拆份，只在第 ${REAL_SHARD_INDEX} 份里跑`, commands: [] };
  }
  // 不点名文件就是跑整个 project。
  const command = (named, repeat, retries) => [
    "test",
    ...named.map(inUi),
    "--project=real",
    ...(repeat > 1 ? [`--repeat-each=${repeat}`] : []),
    `--retries=${retries}`,
    `--shard=${REAL_SHARD_INDEX}/1`,
  ];
  const onceRetries = mode === "full" ? 0 : 1;
  const realFiles = files.filter((file) => file.path.startsWith("ui/") && isReal(file.path));
  if (realFiles.some((file) => !isE2e(file.path))) {
    return { run: true, reason: "本 PR 改了真后台的帮手，real 整组连跑 3 遍", commands: [command([], 3, 0)] };
  }
  const changed = realFiles
    .filter((file) => file.status !== "D")
    .map((file) => file.path)
    .sort();
  if (!changed.length) {
    const reason = files.some(touches) ? "本 PR 改到了真后台用到的路径，跑 real" : "整套包含 real";
    return { run: true, reason, commands: [command([], 1, onceRetries)] };
  }
  const others = allReal.filter((file) => !changed.includes(file));
  if (!others.length) {
    return { run: true, reason: `本 PR 改了真后台的全部 ${changed.length} 个用例文件，连跑 3 遍`, commands: [command([], 3, 0)] };
  }
  return {
    run: true,
    reason: `本 PR 改了真后台的 ${changed.length} 个用例文件，这 ${changed.length} 个连跑 3 遍，其余 ${others.length} 个跑 1 遍`,
    commands: [command(changed, 3, 0), command(others, 1, onceRetries)],
  };
}

// ---- 引用关系（#1284） ----
// 从改动的文件出发，沿 import 往上找出用到它的文件，再把这些文件所在的模块目录（画面、弹层、卡片、部件……）
// 收齐，PR 只跑这些目录下的 e2e。静态分析看得见：`from './x'`、`import './x.css'`、`import('./x')`、
// `import.meta.glob('./*/index.ts')`（通配的每个命中都算一条引用）。看不见的由冒烟兜底（见 smokeFiles）。
// 引用的根目录取自本文件自己的位置，不取调用者的当前目录。
const UI_DIR = resolve(dirname(fileURLToPath(import.meta.url)), "..", "ui");
const SOURCE_EXTS = [".ts", ".tsx", ".js", ".jsx", ".mjs", ".css", ".json"];
const PARSED_RE = /\.(?:tsx?|jsx?|mjs|css)$/;
const FROM_RE = /\bfrom\s*['"](\.[^'"]*)['"]/g;
const BARE_IMPORT_RE = /\bimport\s*['"](\.[^'"]*)['"]/g;
const DYNAMIC_IMPORT_RE = /\bimport\(\s*['"]([^'"]+)['"]\s*\)/g;
const GLOB_CALL_RE = /\bimport\.meta\.glob\(\s*(\[[^\]]*\]|'[^']*'|"[^"]*"|`[^`]*`)/g;
const CSS_IMPORT_RE = /@import\s+(?:url\()?\s*['"](\.[^'"]*)['"]/g;

function walkSource(dir, out) {
  let entries;
  try {
    entries = readdirSync(dir, { withFileTypes: true });
  } catch {
    return out;
  }
  for (const entry of entries) {
    if (entry.name === "node_modules" || entry.name.startsWith(".")) continue;
    const full = join(dir, entry.name);
    if (entry.isDirectory()) walkSource(full, out);
    else if (entry.isFile()) out.push(full);
  }
  return out;
}

/** glob 模式（相对仓库根的 posix 路径）转正则：`*` 不跨目录，`**` 跨目录，`{a,b}` 取其一。 */
function globToRegExp(pattern) {
  let out = "";
  let depth = 0;
  for (let i = 0; i < pattern.length; i++) {
    const c = pattern[i];
    if (c === "*") {
      if (pattern[i + 1] === "*") {
        i++;
        if (pattern[i + 1] === "/") {
          i++;
          out += "(?:.*/)?";
        } else out += ".*";
      } else out += "[^/]*";
    } else if (c === "{") {
      depth++;
      out += "(?:";
    } else if (c === "}" && depth) {
      depth--;
      out += ")";
    } else if (c === "," && depth) out += "|";
    else if (c === "?") out += "[^/]";
    else out += c.replace(/[.+^$()|[\]\\]/g, "\\$&");
  }
  return new RegExp(`^${out}$`);
}

/**
 * ui/src 的引用图。
 * @returns {{files: Set<string>, importers: Map<string, Set<string>>, dynamic: Set<string>, splitPoints: Set<string>}}
 *   files：ui/src 下的所有文件（仓库根相对路径）；importers：被引用文件 → 引用它的文件；
 *   dynamic：被 `import()` 或 import.meta.glob 懒加载的文件；splitPoints：自己带 `import()` 或 import.meta.glob 的文件。
 */
function buildGraph(uiDir = UI_DIR) {
  const srcDir = join(uiDir, "src");
  const repoRoot = dirname(uiDir);
  const toRel = (full) => relative(repoRoot, full).split("\\").join("/");
  const files = new Set(walkSource(srcDir, []).map(toRel));
  const importers = new Map();
  const dynamic = new Set();
  const splitPoints = new Set();
  const link = (from, to, lazy) => {
    if (!importers.has(to)) importers.set(to, new Set());
    importers.get(to).add(from);
    if (lazy) dynamic.add(to);
  };
  const resolveSpec = (from, spec) => {
    const base = posix.normalize(posix.join(posix.dirname(from), spec));
    for (const candidate of [base, ...SOURCE_EXTS.map((ext) => base + ext), ...SOURCE_EXTS.map((ext) => `${base}/index${ext}`)]) {
      if (files.has(candidate)) return candidate;
    }
    return "";
  };
  const all = [...files];
  for (const file of all) {
    if (!PARSED_RE.test(file)) continue;
    let text;
    try {
      text = readFileSync(join(repoRoot, file), "utf8");
    } catch {
      continue;
    }
    for (const re of [FROM_RE, BARE_IMPORT_RE, CSS_IMPORT_RE]) {
      for (const match of text.matchAll(re)) {
        const target = resolveSpec(file, match[1]);
        if (target) link(file, target, false);
      }
    }
    // 不论相对路径还是包名（`import('marked')`），只要有 import() 就是切分点；相对路径的才连得上引用。
    for (const match of text.matchAll(DYNAMIC_IMPORT_RE)) {
      splitPoints.add(file);
      const target = match[1].startsWith(".") ? resolveSpec(file, match[1]) : "";
      if (target) link(file, target, true);
    }
    for (const match of text.matchAll(GLOB_CALL_RE)) {
      splitPoints.add(file);
      for (const literal of match[1].matchAll(/['"`]([^'"`]+)['"`]/g)) {
        const pattern = literal[1];
        // 只看正向的相对模式；`!` 开头的排除项忽略（多算比少算安全）。
        if (!pattern.startsWith(".")) continue;
        const re = globToRegExp(posix.normalize(posix.join(posix.dirname(file), pattern)));
        for (const target of all) {
          if (target === file || !re.test(target)) continue;
          // 登记表（app/registry、cards/registry）的 glob 把每个画面、每张卡片都连到同一个文件上，
          // 跨模块目录的这类引用一追就等于整套，所以不追；它们看不见的部分由冒烟兜底（smokeFiles）。
          // 同一个模块目录里的 glob（工作台挂各块、项目页挂各块）照追。
          if (unitOf(target) === unitOf(file)) link(file, target, true);
          else dynamic.add(target);
        }
      }
    }
  }
  return { files, importers, dynamic, splitPoints };
}

let graphCache = null;
const graph = () => (graphCache ||= buildGraph());

/**
 * 改动的 ui/src 文件波及的模块目录：它自己所在的目录，加上沿 import 往上追到的每个文件所在的目录。
 * @param {string[]} paths 改动的 ui/src 文件（含已删除的：删除的文件只算它自己所在的目录）
 * @returns {Set<string>}
 */
export function referencedUnits(paths, g = graph()) {
  const units = new Set();
  const seen = new Set();
  const queue = [];
  const seed = (file) => {
    if (g.files.has(file) && !seen.has(file)) {
      seen.add(file);
      queue.push(file);
    }
  };
  for (const path of paths) {
    const unit = unitOf(path);
    if (unit) units.add(unit);
    seed(path);
    // 卡片本身的改动：卡片经 cards/registry 的 glob 被各画面渲染（静态 import 看不见这一步），
    // 所以改了某张卡片，用到登记表的画面也要挑进来。只在卡片自己的改动这一跳连上，
    // 改部件（如 Markdown）经卡片再走到画面的不追，否则一个部件的改动会牵出所有渲染卡片的画面。
    if (CARD_DIR_RE.test(path)) seed(CARDS_REGISTRY);
  }
  while (queue.length) {
    const file = queue.pop();
    for (const importer of g.importers.get(file) || []) {
      if (seen.has(importer)) continue;
      seen.add(importer);
      const unit = unitOf(importer);
      if (unit) units.add(unit);
      queue.push(importer);
    }
  }
  return units;
}

const CARDS_REGISTRY = "ui/src/cards/registry.ts";
const CARD_DIR_RE = /^ui\/src\/cards\/[^/]+\//;

/** 这个文件会改变构建产物的切分：自己带 `import()`／import.meta.glob，或者本身就是被懒加载的那一块（#1291）。 */
function changesChunking(path) {
  const g = graph();
  return g.splitPoints.has(path) || g.dynamic.has(path);
}

// 冒烟：每个画面开一次，chrome 和 webkit-390 各一遍。每个画面挑一个 e2e 文件：
// 先找 `<画面名>.e2e.ts`，再找 `page.e2e.ts`，都没有就取文件名排第一的。
// 文件用 Playwright 的位置参数（按文件路径匹配的正则）点名：每个画面只开这一个文件，不拖进同目录的其他用例。
function smokeFiles(allFiles) {
  const byScreen = new Map();
  for (const file of allFiles) {
    const match = SCREEN_RE.exec(file);
    if (!match) continue;
    if (!byScreen.has(match[1])) byScreen.set(match[1], []);
    byScreen.get(match[1]).push(file);
  }
  const picked = [];
  for (const [screen, files] of [...byScreen].sort(([a], [b]) => a.localeCompare(b))) {
    const dir = `ui/src/screens/${screen}/`;
    const pick =
      files.find((file) => file === `${dir}${screen}.e2e.ts`) ||
      files.find((file) => file === `${dir}page.e2e.ts`) ||
      [...files].sort()[0];
    picked.push(pick);
  }
  return picked;
}
// 用「画面目录/文件名」收尾的路径正则点名（/ci/ci-board\.e2e\.ts$）：够唯一，又不写死 src/screens/ 前缀。
const asFilePattern = (file) => {
  const parts = inUi(file).split("/");
  return `/${parts.slice(-2).join("/").replace(/[.+^$()|[\]\\{}]/g, "\\$&")}$`;
};

function planDrive({ mode, files, allE2e, maxShards, headChangedE2e }) {
  const skip = (reason) => ({ run: false, reason, all: false, projects: [], shards: 0, runs: [] });
  const allFiles = allE2e.filter((file) => !isReal(file));

  if (mode === "dev-push") {
    return skip("dev 的 push 不跑整套（#2313）");
  }
  if (!allFiles.length) {
    return skip("仓库里没有页面用例，跳过 Playwright");
  }
  if (mode === "full") {
    return { ...wholeDrive(mode, maxShards, allFiles, [], true), reason: "整套" };
  }
  if (mode !== "pr") {
    // main 的 push（合入的树已在 PR 上测过的跳过由工作流查 PR 决定）和手动运行：整套 chrome。
    return { ...wholeDrive(mode, maxShards, allFiles, [], false), reason: "整套 chrome" };
  }

  const uiFiles = files.filter((file) => file.path.startsWith("ui/"));
  if (!uiFiles.length) {
    return skip("PR 未改动 ui/，跳过 Playwright");
  }
  const relevant = uiFiles.filter((file) => !file.path.startsWith("ui/acceptance/"));
  if (!relevant.length) {
    return skip("PR 只改动了 ui/acceptance/，跳过 Playwright");
  }

  const webkit =
    files.some((file) => INPUT_RE.test(file.path)) ||
    computeAffected(files.map((file) => file.path)).webkit;

  const changedE2e = headChangedE2e;
  // 真正全局的文件、没归类的运行文件（ui/ 下 src 以外的）：拿不准，整套 chrome。
  // ui/src 下的文件一律按引用关系挑（#1284）：沿 import 追到用到它的画面、弹层、卡片、部件。
  let global = false;
  let unmapped = false;
  let smoke = false;
  const srcChanged = [];
  for (const { path } of relevant) {
    if (GLOBAL_RES.some((re) => re.test(path))) {
      global = true;
      continue;
    }
    if (isE2e(path)) {
      // 改动的 e2e 自己所在的模块目录也要带上它的同目录用例（改动的这个另跑 3 遍）。
      if (path.startsWith(SRC_PREFIX) && unitOf(path)) srcChanged.push(path);
      continue;
    }
    if (path.startsWith(SRC_PREFIX) && unitOf(path)) {
      srcChanged.push(path);
      if (SMOKE_TRIGGER_RE.test(path)) smoke = true;
      continue;
    }
    if (RUNTIME_RE.test(path)) unmapped = true;
  }

  if (global || unmapped) {
    const why = global ? "改了全局文件（e2e 帮手、依赖、Playwright 或 vite 配置），整套 chrome" : "改了未归类的运行代码，整套 chrome";
    return { ...wholeDrive("pr", maxShards, allFiles, changedE2e, webkit), reason: why };
  }

  const moduleDirs = referencedUnits(srcChanged);
  const inDirs = allFiles.filter(
    (file) => !changedE2e.includes(file) && [...moduleDirs].some((dir) => file.startsWith(dir)),
  );
  const smokeList = smoke ? smokeFiles(allFiles) : [];
  if (!changedE2e.length && !inDirs.length && !smokeList.length) {
    return skip("受影响的目录里没有 e2e，跳过 Playwright");
  }
  // 要跑 Playwright 时，ui/e2e/ 下的跨画面用例（外壳、sweep、counts）一并跑。
  const mainFiles = allFiles.filter(
    (file) => !changedE2e.includes(file) && (inDirs.includes(file) || file.startsWith("ui/e2e/")),
  );
  const smokeProjects = ["chrome", "webkit-390"];
  const runs = [];
  if (changedE2e.length) runs.push({ files: changedE2e, repeat: 3, retries: 0 });
  if (mainFiles.length) runs.push({ files: mainFiles, repeat: 1, retries: 1 });
  if (smokeList.length) {
    // 冒烟里已经连跑 3 遍的改动用例不重复；点名用位置参数（路径正则），见 smokeFiles。
    const files = smokeList.filter((file) => !changedE2e.includes(file));
    if (files.length) runs.push({ files, repeat: 1, retries: 1, projects: smokeProjects, smoke: true });
  }
  const count = new Set([...changedE2e, ...mainFiles, ...smokeList]).size;
  const parts = "只跑受影响的 e2e 和 ui/e2e/ 跨画面用例";
  return {
    run: true,
    all: false,
    projects: webkit ? ["chrome", "webkit-390"] : ["chrome"],
    shards: Math.min(maxShards, count),
    runs,
    reason: smokeList.length ? `${parts}，外加每个画面一遍冒烟（chrome 和 webkit-390）` : parts,
  };
}

/**
 * @param {{event?: string, refName?: string, baseRef?: string, headRef?: string, full?: boolean|string,
 *   changed?: Array<string|{status: string, path: string}>, e2eFiles?: string[],
 *   baseChunking?: string[], fixtureWorld?: boolean, shardIndex?: number, maxShards?: number}} input
 *   baseChunking：改动前的树上是切分点（带 import()／import.meta.glob，或被懒加载）的改动文件，见 baseChunkingPaths。
 *   fixtureWorld：夹具世界 tests/fixtures/e2e/ 在不在，由命令行入口查磁盘；不传按在算。
 */
export function planChecks(input) {
  const { event = "", refName = "", baseRef = "", headRef = "", shardIndex = 1, maxShards = MAX_SHARDS } = input;
  // durations：每个 e2e 文件的实际用时（毫秒），见 tools/ci-durations.json；缺省时各文件同样重。
  const files = normalizeChanged(input.changed);
  const deleted = new Set(files.filter((file) => file.status === "D").map((file) => file.path));
  const allE2e = (input.e2eFiles || []).filter((file) => isE2e(file) && !deleted.has(file) && file !== BUDGET_E2E).sort();

  let mode;
  if (isFullRun({ event, full: input.full, baseRef, headRef })) mode = "full";
  // dev 和已停用的集成分支 ui-a（#1625）在 push 上只跑 Python，不跑浏览器整套（#2313）。
  else if (event === "push" && (refName === "dev" || refName === "ui-a")) mode = "dev-push";
  else if (event === "push" && refName === "main") mode = "main-push";
  else if (event === "pull_request") mode = "pr";
  else mode = "whole";

  const headChangedE2e = files
    .filter((file) => file.status !== "D" && file.path.startsWith("ui/") && isE2e(file.path) && !isReal(file.path) && file.path !== BUDGET_E2E)
    .map((file) => file.path)
    .sort();

  const scoped = planPython(mode, files);
  const python = { ...scoped, leadSlow: needsLeadSlow(files, scoped.scope) };
  const idle = planIdle({ mode, files, python, fixtureWorld: input.fixtureWorld !== false });
  const drive = planDrive({ mode, files, allE2e, maxShards, headChangedE2e });
  // 按用时把文件分到各份（#1285）。drive.commands 是全部份的命令（只为查看与对照）；
  // 每一份实际跑的是 driveCommandsFor(drive, 份号)。
  drive.partition = partitionFiles(runsUniverse(drive), input.durations || {}, drive.shards);
  drive.commands = drive.runs.filter((run) => run.files.length).map((run) => playwrightArgs(drive, run));
  const real = planReal({
    mode,
    files,
    shardIndex,
    baseChunking: new Set(input.baseChunking || []),
    allReal: allE2e.filter(isReal),
  });
  // 工作流只需要一个「这份要不要干活」的门：drive 和 real 有一个要跑就得留着。
  // 份数取两者的大值：real 只在第 1 份里跑，drive 要几份就开几份（#1206）。
  const playwright = {
    run: drive.run || real.run,
    shards: Math.max(drive.shards, real.run ? REAL_SHARD_INDEX : 0),
  };
  // real 排在 drive 之后：前面挂了就不必再起实例。
  return { mode, python, drive, real, playwright, idle, shardIndex };
}

function playwrightArgs(drive, run) {
  return [
    "test",
    // 冒烟的文件点名用路径正则（asFilePattern）；其余去掉 ui/ 前缀。
    ...(run.smoke ? run.files.map(asFilePattern) : run.files.map(inUi)),
    ...(run.projects || drive.projects).map((name) => `--project=${name}`),
    ...(run.repeat > 1 ? [`--repeat-each=${run.repeat}`] : []),
    `--retries=${run.retries}`,
  ];
}

// ---- 按用时分份（#1285） ----
// 旧做法是 Playwright 的 --shard=i/n，它按用例个数切，四份用时能差一倍（同一轮 25 和 53 分钟）。
// 现在按文件切：每个文件的实际用时（tools/ci-durations.json，从 CI 上传的 Playwright 报告里来）从长到短，
// 每个文件放进当前总用时最少的那一份（LPT 贪心）。算法只看输入，四个份的机器各自算都得到同一个结果。
// 没有用时的新文件按平均值算；一条数据都没有时，各文件同样重，等于按个数均分。
// 一个文件只进一份，所以各份合起来正好是全部点名的文件，不会漏跑，也不会重复跑。
export const DURATIONS_PATH = join(dirname(fileURLToPath(import.meta.url)), "ci-durations.json");

/**
 * @param {string[]} files
 * @param {Record<string, number>} durations 文件 → 毫秒
 * @param {number} shards
 * @returns {Record<string, number>} 文件 → 份号（从 1 起）
 */
export function partitionFiles(files, durations = {}, shards = 1) {
  const out = {};
  if (!(shards >= 1) || !files.length) return out;
  const known = Object.values(durations).filter((ms) => Number.isFinite(ms) && ms >= 0);
  const average = known.length ? known.reduce((sum, ms) => sum + ms, 0) / known.length : 1;
  // 至少 1 毫秒：0 的文件不能全堆进第 1 份（那样别的份会空着）。
  const weight = (file) => Math.max(1, Number.isFinite(durations[file]) && durations[file] >= 0 ? durations[file] : average);
  const order = [...new Set(files)].sort((a, b) => weight(b) - weight(a) || (a < b ? -1 : a > b ? 1 : 0));
  const load = Array.from({ length: shards }, () => 0);
  for (const file of order) {
    let pick = 0;
    for (let i = 1; i < shards; i++) if (load[i] < load[pick]) pick = i;
    load[pick] += weight(file);
    out[file] = pick + 1;
  }
  return out;
}

function runsUniverse(drive) {
  return [...new Set(drive.runs.flatMap((run) => run.files))].sort();
}

/**
 * 这一份要跑的 drive 命令：每条命令只点名分给这一份的文件；这一份一个文件都没分到的命令不出现。
 * 绝不能给一条「没有文件」的命令：Playwright 不带文件参数就是跑全部，会让这一份把别份的用例也跑一遍。
 * @param {object} drive planChecks 产出的 drive
 * @param {number} shardIndex 份号（从 1 起）
 * @returns {string[][]}
 */
export function driveCommandsFor(drive, shardIndex) {
  const commands = [];
  for (const run of drive.runs) {
    const mine = run.files.filter((file) => drive.partition?.[file] === shardIndex);
    if (mine.length) commands.push(playwrightArgs(drive, { ...run, files: mine }));
  }
  return commands;
}

/**
 * 把一次运行的 Playwright JSON 报告（每份一个）合成「文件 → 总用时（毫秒）」。
 * 用时是这个文件下所有用例、所有 project、所有重试的 duration 之和；真后台（real）的文件不计。
 * @param {object[]} reports
 * @returns {Record<string, number>}
 */
export function durationsOfRun(reports) {
  const sums = {};
  const addSuite = (suite, fallbackFile) => {
    const file = suite?.file || fallbackFile;
    for (const spec of suite?.specs || []) {
      const rel = spec.file || file;
      if (!rel || isReal(`/${rel}`)) continue;
      const key = `ui/${rel}`;
      for (const test of spec.tests || []) {
        for (const result of test.results || []) sums[key] = (sums[key] || 0) + (Number(result.duration) || 0);
      }
    }
    for (const child of suite?.suites || []) addSuite(child, file);
  };
  for (const report of reports) for (const suite of report?.suites || []) addSuite(suite, suite?.file);
  return sums;
}

/**
 * 多次运行的用时取平均：某文件只在其中几次出现，就只对那几次取平均。
 * @param {Record<string, number>[]} runs 每次运行的 durationsOfRun 结果
 * @returns {Record<string, number>}
 */
export function averageDurations(runs) {
  const total = {};
  const count = {};
  for (const run of runs) {
    for (const [file, ms] of Object.entries(run)) {
      total[file] = (total[file] || 0) + ms;
      count[file] = (count[file] || 0) + 1;
    }
  }
  return Object.fromEntries(Object.keys(total).sort().map((file) => [file, Math.round(total[file] / count[file])]));
}

/** 读 tools/ci-durations.json 的 files；文件不存在就当没有数据（各文件同样重）。 */
export function loadDurations(path = DURATIONS_PATH) {
  if (!existsSync(path)) return {};
  return JSON.parse(readFileSync(path, "utf8")).files || {};
}

/**
 * 从若干次运行的报告目录生成用时数据。目录结构同 CI 下载的产物：每个子目录里一份 playwright.json
 * （gh run download <run> -n reports-playwright-N -D <dir>/N）。
 * @param {string[]} runDirs
 * @returns {{runs: string[], files: Record<string, number>}}
 */
export function durationsFromRunDirs(runDirs) {
  const runs = runDirs.map((dir) => {
    const reportFiles = readdirSync(dir, { withFileTypes: true })
      .filter((entry) => entry.isDirectory())
      .map((entry) => join(dir, entry.name, "playwright.json"))
      .filter((path) => existsSync(path));
    const reports = reportFiles.map((path) => JSON.parse(readFileSync(path, "utf8")));
    if (!reports.length) throw new Error(`${dir} 下没有子目录里的 playwright.json`);
    return durationsOfRun(reports);
  });
  return { runs: runDirs.map((dir) => dir.split("/").filter(Boolean).pop()), files: averageDurations(runs) };
}

/**
 * `--list` 的 JSON 报告里这一份会跑多少个用例（含嵌套 suite）。
 * 分片按用例组分配，一组用例只落在一份里：文件比份数少时，后面几份一个都分不到。
 * @param {object} report
 * @returns {number}
 */
export function countListedTests(report) {
  const inSuite = (suite) =>
    (Array.isArray(suite?.specs) ? suite.specs.length : 0) +
    (Array.isArray(suite?.suites) ? suite.suites.reduce((n, child) => n + inSuite(child), 0) : 0);
  return (Array.isArray(report?.suites) ? report.suites : []).reduce((n, suite) => n + inSuite(suite), 0);
}

/**
 * 这一份一个用例都没分到时的日志：明确跳过、写清原因，不静默通过（#1169）。
 * @param {{command: string[]}} options
 * @returns {string}
 */
export function emptyShardNote({ command }) {
  return `跳过 Playwright：${command.join(" ")} 这一份一个用例都没分到，不跑。`;
}

// ---- 命令行 ----

const git = (args) => {
  const result = spawnSync("git", ["--no-pager", ...args], { encoding: "utf8" });
  if (result.error) throw result.error;
  return result.status === 0 ? result.stdout.trim() : "";
};

function prBase(baseRef) {
  const parents = git(["rev-list", "--parents", "-n", "1", "HEAD"]).split(/\s+/).slice(1);
  let base = parents.length === 2 ? parents[0] : "";
  if (!base && baseRef) base = git(["merge-base", "HEAD", `origin/${baseRef}`]);
  if (!base) base = git(["merge-base", "HEAD", "origin/dev"]) || git(["merge-base", "HEAD", "origin/main"]) || "HEAD~1";
  return base;
}

function prChangedFiles(base) {
  return parseNameStatus(git(["diff", "--name-status", "--no-renames", base, "HEAD"]));
}

/**
 * 改动前的树（base）上，这些路径里哪些是切分点：自己带 import()／import.meta.glob，或被它们懒加载。
 * 用 `git archive base ui/src` 把改动前的 ui/src 解到临时目录，建一份引用图再查。取不到时返回空。
 * @param {string} base 提交
 * @param {string[]} paths 仓库根相对路径
 * @returns {string[]}
 */
export function baseChunkingPaths(base, paths) {
  if (!base || !paths.length) return [];
  const dir = mkdtempSync(join(tmpdir(), "ci-plan-base-"));
  try {
    const result = spawnSync("sh", ["-c", 'git --no-pager archive "$0" ui/src | tar -x -C "$1"', base, dir]);
    if (result.status !== 0) return [];
    const g = buildGraph(join(dir, "ui"));
    return paths.filter((path) => g.splitPoints.has(path) || g.dynamic.has(path));
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

export function parseNameStatus(text) {
  return String(text || "")
    .split("\n")
    .map((line) => line.trimEnd())
    .filter(Boolean)
    .map((line) => {
      const [status, ...rest] = line.split("\t");
      return rest.length ? { status, path: rest.join("\t") } : { status: "M", path: status };
    });
}

/** 把几段跑各自的 Playwright 报告并成一份。 */
function mergeReports(reports) {
  const merged = {};
  for (const report of reports) {
    if (Array.isArray(report?.suites)) merged.suites = [...(merged.suites || []), ...report.suites];
  }
  return merged;
}

function lookup(object, dotted) {
  return dotted.split(".").reduce((value, key) => (value == null ? value : value[key]), object);
}

/** `npx playwright test … --list --reporter=json`：数这一份要跑多少用例，并带回用例清单（总时限到了时要列名字）。 */
function listTests(uiDir, args) {
  const result = spawnSync("npx", ["playwright", ...args, "--list", "--reporter=json"], {
    cwd: uiDir,
    encoding: "utf8",
    maxBuffer: 128 * 1024 * 1024,
  });
  if (result.error) return { ok: false, count: 0, specs: [], error: result.error.message };
  if (result.status !== 0) return { ok: false, count: 0, specs: [], error: `退出码 ${result.status}` };
  try {
    const report = JSON.parse(result.stdout);
    return { ok: true, count: countListedTests(report), specs: listedSpecs(report), error: "" };
  } catch {
    return { ok: false, count: 0, specs: [], error: "--list 的输出不是 JSON" };
  }
}

/** 报告或清单里的每一条用例（嵌套 suite 也算）。 */
function forEachSpec(report, fn) {
  const walk = (suite) => {
    for (const spec of suite?.specs || []) fn(spec);
    for (const child of suite?.suites || []) walk(child);
  };
  for (const suite of report?.suites || []) walk(suite);
}

/** `--list` 输出里的用例，每条 { id, file, title }。id 在清单和报告里是同一个。 */
export function listedSpecs(report) {
  const out = [];
  forEachSpec(report, (spec) => out.push({ id: spec.id, file: spec.file, title: spec.title }));
  return out;
}

/**
 * 总时限到了以后，这一段里哪些用例没有得出结论。
 * 有结论＝报告里至少有一条结果的状态是 passed、failed、timedOut、flaky 之类（不是 skipped，也不是 interrupted）。
 * Playwright 的 JSON 报告分不出「总时限打断时正在跑」和「还没开始」：被打断的用例报成 skipped、时长 0，
 * 没开始的报成没有结果。所以两类合成一类，只列名字。条件跳过（test.skip 按项目跳）的用例也会落在这一类里。
 * @param {Array<{id: string, file: string, title: string}>} listed 这一段 --list 出来的用例
 * @param {object | null} report 这一段跑完后的 JSON 报告，写坏或没写时传 null
 * @returns {Array<{id: string, file: string, title: string}>}
 */
export function unconcludedSpecs(listed, report) {
  const concluded = new Set();
  forEachSpec(report, (spec) => {
    const results = (spec.tests || []).flatMap((test) => test.results || []);
    if (results.some((result) => result.status !== "skipped" && result.status !== "interrupted")) {
      concluded.add(spec.id);
    }
  });
  return listed.filter((spec) => !concluded.has(spec.id));
}

/** 总时限到时把没有结论的用例名写进日志（stderr，失败时才看得见）。 */
function logUnconcluded(listed, report) {
  const unconcluded = unconcludedSpecs(listed, report);
  if (!unconcluded.length) {
    console.error("ci-plan: 清单里的用例都有结论，没有未跑完的。");
    return;
  }
  const name = (spec) => `${spec.file} › ${spec.title}`;
  console.error(
    `ci-plan: 没有结论的用例 ${unconcluded.length} 条（总时限到时在跑或还没开始，报告分不出；可能含条件跳过的）：\n` +
      unconcluded.map((spec) => `  - ${name(spec)}`).join("\n"),
  );
}

function runningAsCli() {
  const entry = process.argv[1];
  if (!entry || !entry.endsWith("ci-plan.mjs")) return false;
  try {
    return import.meta.url === pathToFileURL(realpathSync(entry)).href;
  } catch {
    return true;
  }
}

function main(argv) {
  const opts = { get: "", planFile: "", stdin: false, run: false, write: "", makeDurations: [] };
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === "--get") opts.get = argv[++i];
    else if (arg === "--make-durations") opts.makeDurations.push(argv[++i]);
    else if (arg === "--plan-file") opts.planFile = argv[++i];
    else if (arg === "--write") opts.write = argv[++i];
    else if (arg === "--files-stdin") opts.stdin = true;
    else if (arg === "--run") opts.run = true;
    else throw new Error(`未知参数 ${arg}`);
  }

  // 用时数据（#1285）：从若干次 CI 运行的报告目录（每个 run 一个目录）生成 tools/ci-durations.json 的内容，打印到标准输出。
  //   node tools/ci-plan.mjs --make-durations <run目录> [--make-durations <run目录> ...] > tools/ci-durations.json
  if (opts.makeDurations.length) {
    console.log(JSON.stringify(durationsFromRunDirs(opts.makeDurations), null, 2));
    return;
  }

  let plan;
  if (opts.planFile && !opts.write) {
    plan = JSON.parse(readFileSync(opts.planFile, "utf8"));
  } else {
    const env = process.env;
    const event = env.EVENT || "";
    let changed = [];
    let baseChunking = [];
    if (opts.stdin) changed = parseNameStatus(readFileSync(0, "utf8"));
    else if (event === "pull_request") {
      const base = prBase(env.BASE_REF || "");
      changed = prChangedFiles(base);
      baseChunking = baseChunkingPaths(
        base,
        changed
          .filter((file) => file.status !== "A" && /^ui\/src\//.test(file.path) && !isE2e(file.path))
          .map((file) => file.path),
      );
    }
    const e2eFiles = git(["ls-files", "ui"]).split("\n").filter(isE2e);
    plan = planChecks({
      event,
      refName: env.REF_NAME || "",
      baseRef: env.BASE_REF || "",
      headRef: env.HEAD_REF || "",
      full: env.FULL || "",
      changed,
      e2eFiles,
      baseChunking,
      fixtureWorld: existsSync(resolve(dirname(fileURLToPath(import.meta.url)), "..", "tests/fixtures/e2e")),
      durations: loadDurations(),
      shardIndex: Number(env.SHARD_INDEX || 1),
      maxShards: Number(env.TOTAL_SHARDS || MAX_SHARDS),
    });
    if (opts.write) writeFileSync(opts.write, JSON.stringify(plan));
  }

  if (opts.run) {
    // 两段跑（改动用例连跑 3 遍、其余一遍）各写一份 .reports/playwright.json，后一段会盖掉前一段。
    // 逐段存下来，跑完把两段合成一份写回去，读报告的（dev-red、--make-durations）才看得到每一段。
    const uiDir = resolve(dirname(fileURLToPath(import.meta.url)), "..", "ui");
    const reportPath = join(uiDir, ".reports/playwright.json");
    const reports = [];
    let status = 0;
    // 总时限（#1267）：只有工作流设了开始时刻（CI）才启用；本机不设，每段都不带 --global-timeout。
    const budgetStart = Number(process.env.DRIVE_BUDGET_START_MS || 0);
    const budgeted = budgetStart > 0;
    // drive 的命令和 real 的命令按顺序跑。real 的结论不记在前面的命令上（#1206）：
    // 原来一条失败就 break，chrome 一出错 real 就跟着不跑，于是又回到「该跑没跑、还看不出」的旧样子。
    // 现在每条都跑，只要有一条没过就整份没过；路径/数用例的硬错误仍然当场停下。
    // 这一份只跑分给它的文件（按用时分份，#1285）；real 照旧按份号在 planChecks 里决定。
    // 计划里有分份信息（planChecks 产出的都有）时，只跑分给这一份的文件；没有时按计划里的命令原样跑。
    const shard = plan.shardIndex ?? Number(process.env.SHARD_INDEX || 1);
    const driveCommands = plan.drive.partition ? driveCommandsFor(plan.drive, shard) : plan.drive.commands;
    if (!driveCommands.length && plan.drive.run) console.log("本份没有分到 drive 的用例，跳过 drive。");
    const commands = [...driveCommands, ...(plan.real?.run ? plan.real.commands : [])];
    for (const args of commands) {
      const isReal = args.includes("--project=real");
      // 不带 --pass-with-no-tests：一条用例都没分到时先数一遍，明确跳过并写一行原因（#1169）。
      // 列举失败当失败处理：语法错、装不上依赖这些不能让一份静默通过。
      // 这里也是「应该跑却没跑起来要报红」的关口（#1206）：real 的 project 没登记时
      // `--list` 会退出非 0（`Project(s) "real" not found`），不会静默算过。
      const listed = listTests(uiDir, args);
      if (!listed.ok) {
        console.error(`ci-plan: 无法列出 ${args.join(" ")} 的用例：${listed.error}`);
        status = 1;
        break;
      }
      if (!listed.count) {
        // real 那条命令一个用例都数不到，说明这一轮该跑却没跑起来，要红，不能静默算过（#1206）。
        if (isReal) {
          console.error(`ci-plan: real 一个用例都没跑（${args.join(" ")}），该跑却没跑起来。`);
          status = 1;
          continue;
        }
        console.log(emptyShardNote({ command: args }));
        continue;
      }
      // 总时限（#1267）：这一段开跑前看还剩多少。剩下的不够跑一段，这一段判红、不起 Playwright，后面的段同样。
      let timeoutArgs = [];
      if (budgeted) {
        const left = budgetLeft(budgetStart, Date.now());
        if (left < MIN_SEGMENT_MS) {
          console.error(`ci-plan: Playwright 总时限（${DRIVE_BUDGET_MS / 60000} 分钟）已到，只剩 ${Math.max(0, left)} 毫秒，不够跑这一段，判红，不开跑：${args.join(" ")}`);
          logUnconcluded(listed.specs, null);
          status = 1;
          continue;
        }
        timeoutArgs = [`--global-timeout=${left}`];
      }
      rmSync(reportPath, { force: true });
      console.log(`+ npx playwright ${args.join(" ")}${timeoutArgs.map((arg) => ` ${arg}`).join("")}`);
      const result = spawnSync("npx", ["playwright", ...args, ...timeoutArgs], { stdio: "inherit", cwd: uiDir });
      let report = null;
      if (existsSync(reportPath)) {
        try {
          report = JSON.parse(readFileSync(reportPath, "utf8"));
          reports.push(report);
        } catch {
          // 写坏的报告当没写。
        }
      }
      if (result.status !== 0) status = result.status ?? 1;
      // 这一段跑完时时限已经用完，说明它是被总时限停下的：列出卡住的和没跑完的用例，后面的段不再开跑。
      if (budgeted && result.status !== 0 && budgetLeft(budgetStart, Date.now()) <= 0) {
        console.error(`ci-plan: Playwright 总时限（${DRIVE_BUDGET_MS / 60000} 分钟）已到，在 ${args.join(" ")} 这一段停下，后面的段不再开跑。`);
        logUnconcluded(listed.specs, report);
      }
    }
    if (reports.length) writeFileSync(reportPath, JSON.stringify(mergeReports(reports)));
    if (status) process.exit(status);
    return;
  }
  const value = opts.get ? lookup(plan, opts.get) : plan;
  console.log(typeof value === "string" ? value : JSON.stringify(value));
}

if (runningAsCli()) {
  try {
    main(process.argv.slice(2));
  } catch (error) {
    console.error(`ci-plan: ${error?.message || error}`);
    process.exit(2);
  }
}
