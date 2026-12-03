# OrcBoard UI

- 安装依赖：`npm ci`（生产环境）或 `npm install`。
- 运行检查：`npm run check`（由 `node scripts/check.mjs` 逐步执行检查，失败即停）。
- 规矩清单：禁止 `any`、禁止 `@ts-ignore` 与 `@ts-expect-error`、除 `as const` 外禁止所有类型断言、`src/screens/<id>/` 互不引用且仅经 `src/ui/` 引用 Radix、严格单向依赖 `app → screens / overlays → cards → parts → ui` 且 `model` 只被引用（`ui/src` 不引用外部路径）、禁止直接渲染未经 `parts/Text` 处理的后台字符串、单文件不超过 400 行、仅 `parts/Markdown` 可用 `dangerouslySetInnerHTML`。

## 检查总入口

运行 `npm run check`（入口为 `node scripts/check.mjs`）按固定顺序逐步执行检查，任意一步退出码非 0 立即以相同退出码终止并输出失败步骤：

1. `node scripts/gen-types.mjs`（`gen-types`）
2. `tsc --noEmit`（`tsc`）
3. `oxlint`（`oxlint`）
4. `eslint .`（`eslint`）
5. `node scripts/check-registry.mjs`（`check-registry`）
6. `node scripts/quarantine.mjs`（`quarantine`）
7. `vitest run`，同时输出 JSON 报告至 `ui/.reports/vitest.json`（`vitest`，参数 `--reporter=default --reporter=json --outputFile=.reports/vitest.json`）
8. `vite build`（`build`）
9. `node scripts/perf-budget.mjs`（`perf-budget`）

### 跳过规则

第 1、5、6、9 步对应的脚本文件不存在时跳过该步，打印一行 `跳过：<脚本名>（还没有）`，不算失败。其余步骤一律要跑。

### 单步与断点运行

支持 `--only <步骤名>` 和 `--from <步骤名>`，方便单张工单只跑自己那一步。步骤名即上述脚本名或命令名去掉扩展名（`gen-types`、`tsc`、`oxlint`、`eslint`、`check-registry`、`quarantine`、`vitest`、`build`、`perf-budget`）。

### 扩展约定

后来的单只新建自己的脚本，不改 `check.mjs` 和 `package.json`。


## 真后台

夹具实例：`ui/scripts/fixture-instance.sh <端口>`。它把 `tests/fixtures/e2e` 的状态拷到临时目录，用 `orcboard ui-build --dir` 编一份页面产物，起一个非只读的 `server.py`。PATH 最前放记录型假 herdr（`tools/rec-bin`），它只记录调用、不执行真命令。端口须为 1024–65535 的整数，给 7788 直接拒绝（退出码 2）。启动后打印 `FIXTURE_URL=`、`FIXTURE_REC_LOG=`、`FIXTURE_WORK=` 三行；Ctrl-C 或 SIGTERM 停掉服务并删除临时目录。

真后台用例在 `ui/e2e/real/`，归 `real` 项目，默认命令不跑，每晚整套跑。运行：

```
PLAYWRIGHT_REAL=1 npx playwright test --project=real ui/e2e/real
```

- `schema.e2e.ts`：拒绝 7788；实例起得来；实例上每个 JSON GET 的回包过 schema；`docs/contract/samples/` 每份样本过 schema。
- `volume.e2e.ts`：用真实大小的样本 `board-02.json`（11 个项目、147 行）量首屏和一轮轮询的主线程耗时，写进 `ui/.reports/real-volume.json`。预算由定值那张单定，这里只记录、不判定。
- `support.ts`：起夹具实例、找空闲端口、按 schema 的 `$id` 取校验器。

要点：

- 页面产物从 HEAD 的 `ui/` 导出编译，没提交的改动不在里面。
- 用例不向真实窗格发字，也不调真模型；假 herdr 的调用记录在 `FIXTURE_REC_LOG` 指向的文件里。
- 实例启动后、首轮采集完成前，`/api/board` 的行 `repo` 为 `null`，不过 schema。用例等 `collected_seconds` 变成数字后才校验（`support.ts` 的 `waitForFirstCollection`）。这条启动窗口的问题要单独处理。
