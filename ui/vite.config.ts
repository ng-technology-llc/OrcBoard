import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import { resolve, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { existsSync } from 'node:fs';

const __dirname = dirname(fileURLToPath(import.meta.url));

/** 工作台画面的根模块：它静态导入到的模块都在工作台首屏（#1778） */
const WORKBENCH_ROOT = resolve(__dirname, 'src/screens/workbench/Workbench.tsx');

interface ModuleGraph {
  getModuleInfo(id: string): { importedIds: readonly string[] } | null;
}

/** 从工作台根顺着静态导入走到的全部模块；每次构建只走一遍（buildStart 清掉上一次的） */
let workbenchSeen: Set<string> | null = null;
function workbenchImports(graph: ModuleGraph): Set<string> {
  if (workbenchSeen) return workbenchSeen;
  const ids = new Set<string>();
  const stack = [WORKBENCH_ROOT];
  while (stack.length > 0) {
    const id = stack.pop();
    if (id === undefined || ids.has(id)) continue;
    ids.add(id);
    stack.push(...(graph.getModuleInfo(id)?.importedIds ?? []));
  }
  workbenchSeen = ids;
  return ids;
}

export default defineConfig(({ command }) => {
  // 部件测试页只给 dev server 用（e2e 都走 `vite` 起的服务访问 /parts.html）。构建产物一律不带它：
  // 以前 PLAYWRIGHT_TEST=1 会让 build 也把它当入口，首屏 chunk 里混进部件页，真后台打开看板先渲染「部件测试页」（#1291）。
  const withPartsPage = command === 'serve';
  const partsHtmlPath = resolve(__dirname, 'e2e/support/parts-page/index.html');

  return {
    plugins: [
      react(),
      {
        name: 'workbench-imports-reset',
        buildStart() {
          workbenchSeen = null;
        },
      },
      {
        name: 'parts-page-entry',
        configureServer(server) {
          server.middlewares.use((req, _res, next) => {
            if (req.url && (req.url === '/parts.html' || req.url.startsWith('/parts.html?'))) {
              req.url = '/e2e/support/parts-page/index.html';
            }
            next();
          });
        },
      },
    ],
    build: {
      outDir: 'dist',
      emptyOutDir: true,
      rolldownOptions: {
        output: {
          // 首屏的静态依赖合成一个 chunk（#1244）：现在它们被切成十来个几百字节的小块，
          // 每块一次请求、光响应头就三百多字节。合成一块只发一次请求。
          advancedChunks: {
            groups: [
              { name: 'initial', tags: ['$initial'] },
              // 对话框（ui/Dialog 与 Radix Dialog）只有点开弹层才用到：单独一块，不跟着共用块进工作台首屏（#1508）。
              // Radix Dialog 自己的依赖（关层、焦点圈、锁滚动、aria-hidden 那一串）也一样只在弹层里用，
              // 以前落进共用块，工作台首屏白下约 9 KB（#1686）。
              // 面板 ui/Sheet 也是 Radix Dialog 做的，同样只在点开面板时用：工单页和手机聊天页（#1644）都用它，
              // 不归到这里就会因为两处共用落进共用块，把 Radix Dialog 带进工作台首屏
              {
                name: 'dialog',
                includeDependenciesRecursively: false,
                test: /node_modules[\\/](@radix-ui|react-remove-scroll|react-remove-scroll-bar|react-style-singleton|use-sidecar|use-callback-ref|aria-hidden|get-nonce|tslib)[\\/]|src[\\/]ui[\\/](Dialog|Sheet)\.tsx/,
              },
              // 几个画面共用的小模块合成一块：每块一次请求、光响应头就三百多字节（#1244）。
              // 工作台首屏不导入的共用模块另成一块（#1778）：比如详情弹层和面板「领队」段都用的 DoingPane、
              // 收件箱和首页用的分组列表，只因为被两个按需下载的块共用就落进共用块，工作台首屏白下约 4 KB
              { name: (id, ctx) => (workbenchImports(ctx).has(id) ? 'shared' : 'shared-more'), minShareCount: 2 },
            ],
          },
        },
        input: (() => {
          const inputs: Record<string, string> = {
            main: resolve(__dirname, 'index.html'),
          };
          if (withPartsPage && existsSync(partsHtmlPath)) {
            inputs.parts = partsHtmlPath;
          }
          return inputs;
        })(),
      },
    },
  };
});
