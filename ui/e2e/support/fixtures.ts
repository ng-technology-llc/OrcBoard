import { test as baseTest, expect } from '@playwright/test';
import type { Page, Route, Request as PlaywrightRequest } from '@playwright/test';
import type { Board } from '../../src/api/types';
import { applyPatch, applySinglePatch } from './scenario';
import {
  createContractAjv,
  findValidator,
  validateSchema,
  checkStrict,
  checkStrictAll,
  getStrictAjv,
  schemaAliasMap,
  sharedAjv,
  strictEnabled,
} from './contract-ajv';
import type { SchemaProblem, StrictKind } from './contract-ajv';
import { DEFAULT_GET_REPLIES, defaultPostReply } from './default-replies';
import { readScenario } from './scenes';
import type { ScenarioAfterRule, ScenarioFile } from './scenes';
import {
  strictState,
  getStrictViolations,
  takeStrictViolations,
  recordViolation,
  throwIfStrictViolations,
  globToRegExp,
  strictForCurrentTest,
} from './strict-state';
import type { StrictViolation } from './strict-state';
import { deadRoutesBefore, internalRoute, watchRoutes } from './route-watch';

export { expect, applyPatch, applySinglePatch };
// 开页面统一用 gotoReady（#1429）：从这里再导出，省得每个用例文件各自多一行 import
export { gotoReady } from './open-ready';
export {
  createContractAjv,
  findValidator,
  validateSchema,
  checkStrict,
  checkStrictAll,
  getStrictAjv,
  strictEnabled,
  readScenario,
  getStrictViolations,
  takeStrictViolations,
  throwIfStrictViolations,
};
export type { SchemaProblem, StrictKind, ScenarioAfterRule, ScenarioFile, StrictViolation };

export interface RecordedRequest {
  method: string;
  url: string;
  body: unknown;
  headers: Record<string, string>;
  timestamp: number;
}

export interface MockBackend {
  getBoard: () => Board;
  setBoard: (b: Board) => void;
  getRequests: () => RecordedRequest[];
  findRequests: (endpoint: string, method?: string) => RecordedRequest[];
  assertPosted: (endpoint: string, count: number, expectedBody?: unknown) => void;
  assertPost: (endpoint: string, expectedBody?: unknown, count?: number) => void;
}

/**
 * 拦截 /api/* 请求并挂载假后台
 */
export interface MockOptions {
  /** 严格模式；不传就看当前用例文件（基线里的照旧宽松，其余默认严格） */
  strict?: boolean;
}

export interface MockBoardOptions extends MockOptions {
  /**
   * 宽松：非严格时不拿 board.schema.json 校验场景数据（手机页、现状栏的老场景不合格式，
   * 合成一套之前它们从不校验）。严格模式下此项无效，照样校验——那正是要揪出来的。
   */
  lenient?: boolean;
  /**
   * 追加的 after 规则（收到某个请求之后换数据）：先把场景展开成看板再交进来的帮手（phoneBoard）用，
   * 免得场景文件里的 after 丢掉（#1916，E1·一·洞 1b）。排在场景自带的 after 之后。
   */
  after?: ScenarioAfterRule[];
}

/** 地址的路径部分；endpoint 可以写成 /api/x、带查询串的 /api/x?a=1，也可以是完整地址 */
function pathOf(urlOrPath: string): string {
  return new URL(urlOrPath, 'http://127.0.0.1').pathname;
}

export async function mockBoard(
  page: Page,
  scene: string | ScenarioFile | Board | Record<string, unknown>,
  opts: MockBoardOptions = {},
): Promise<MockBackend> {
  const strict = opts.strict ?? strictForCurrentTest();
  const state = strictState(page);
  const checkScene = (b: Board): void => {
    if (strict) {
      // 严格：记成违规而不是抛错，让用例继续往下跑，后面的违规也能一并列出来
      for (const problem of checkStrictAll('board.schema.json', b)) recordViolation(page, problem);
    } else if (!opts.lenient) {
      validateSchema('board.schema.json', b, sharedAjv, false);
    }
  };
  const resolved = readScenario(scene);
  checkScene(resolved.board);

  let currentBoard = resolved.board;
  const afterRules = [...resolved.after, ...(opts.after ?? [])];
  const requests: RecordedRequest[] = [];
  // mockBoard 之前手写的 /api/* 路由是死代码（E2·共因 1）：请求由这里回的时候，严格模式下记违规
  const deadRoutesFor = deadRoutesBefore(page);

  const backend: MockBackend = {
    getBoard: () => currentBoard,
    setBoard: (b: Board) => {
      checkScene(b);
      currentBoard = b;
    },
    getRequests: () => requests,
    findRequests: (endpoint: string, method?: string) => {
      // 按路径精确比（#1916，U·四·S3）：/api/answer 不把 /api/answer-dialog 算进去，查询串不比
      const want = pathOf(endpoint);
      return requests.filter((r) => {
        const urlMatches = pathOf(r.url) === want;
        const methodMatches = method ? r.method.toUpperCase() === method.toUpperCase() : true;
        return urlMatches && methodMatches;
      });
    },
    assertPosted: (endpoint: string, count: number, expectedBody?: unknown) => {
      backend.assertPost(endpoint, expectedBody, count);
    },
    assertPost: (endpoint: string, expectedBody?: unknown, count: number = 1) => {
      const want = pathOf(endpoint);
      const matches = requests.filter((r) => r.method === 'POST' && pathOf(r.url) === want);
      expect(matches).toHaveLength(count);
      const first = matches[0];
      if (expectedBody !== undefined && first !== undefined) {
        expect(first.body).toEqual(expectedBody);
      }
    },
  };

  await internalRoute(page, '**/api/**', async (route: Route, request: PlaywrightRequest) => {
    const url = request.url();
    const method = request.method();
    const pathname = new URL(url).pathname;
    // vite 开发服务器的源码模块（/src/api/board.ts 等）也经过这条通配：照旧交给开发服务器，不记进请求（#1916，U·四·S3）
    if (!pathname.startsWith('/api/')) {
      await route.continue();
      return;
    }
    let body: unknown = null;
    const postData = request.postData();
    if (postData) {
      try {
        body = JSON.parse(postData);
      } catch {
        body = postData;
      }
    }

    requests.push({
      method,
      url,
      body,
      headers: request.headers(),
      timestamp: Date.now(),
    });

    const reqKey = `${method} ${pathname}`;
    for (const rule of afterRules) {
      if (rule.on === reqKey || rule.on === `${method} ${url}`) {
        const patchedData = applyPatch(
          JSON.parse(JSON.stringify(currentBoard)),
          rule.patch,
        );
        currentBoard = JSON.parse(JSON.stringify(patchedData));
      }
    }

    if (strict) for (const v of deadRoutesFor(url)) recordViolation(page, v);

    if (strict && state.endpoints.some((re) => re.test(url))) {
      // 这个地址登记过 mockEndpoint，交给更早登记的那条路由处理
      await route.fallback();
      return;
    }

    if (pathname === '/api/board') {
      checkScene(currentBoard);
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(currentBoard),
      });
      return;
    }

    if (pathname === '/api/health') {
      const reply = strict
        ? {
            ok: true,
            threads: {},
            lock: { holder: null, held_seconds: 0 },
            store: 'ok',
            started_seconds: 0,
          }
        : { ok: true, healthy: true, timestamp: new Date().toISOString() };
      if (strict) {
        const problem = checkStrict('endpoints/health.schema.json', reply);
        if (problem) recordViolation(page, problem);
      }
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(reply),
      });
      return;
    }

    // #2227：页面的推送连接 /api/events 默认回 204（EventSource 收到 204 就关、不自动重连），页面照旧走 2 秒轮询，
    // 现有用例的行为不变。要测推送的用例用 page.addInitScript 换一个测试控制的假 EventSource（见 timeline-live-2218.e2e.ts）。
    if (pathname === '/api/events') {
      await route.fulfill({ status: 204, body: '' });
      return;
    }

    if (strict) {
      const actionName = pathname.replace('/api/', '');
      // 动作名里的斜杠在契约文件名里是短横线：/api/resources/viewing → actions/resources-viewing.schema.json
      const schemaFile = `actions/${actionName.replace(/\//g, '-')}.schema.json`;
      const defaultGet = method === 'GET' ? DEFAULT_GET_REPLIES[pathname] : undefined;
      if (defaultGet) {
        // 没登记 mockEndpoint 的 GET：回一份合格的默认回复（#1204），回复自己也要过格式说明
        const problem = checkStrict(defaultGet.schema, defaultGet.reply);
        if (problem) recordViolation(page, problem);
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(defaultGet.reply),
        });
        return;
      }
      if (method !== 'POST') {
        recordViolation(page, {
          kind: '没登记的接口',
          detail: `${method} ${pathname}（没有登记假回复，已回 404）`,
        });
        await route.fulfill({
          status: 404,
          contentType: 'application/json',
          body: JSON.stringify({ error: 'E2E_STRICT: 没登记的接口' }),
        });
        return;
      }
      const reply = defaultPostReply(pathname, body);
      const replyProblem = checkStrict(schemaFile, reply);
      if (replyProblem?.kind === 'schema 缺') {
        recordViolation(page, {
          kind: 'schema 缺',
          detail: `POST ${pathname} 没有 ${schemaFile}（已回 404）`,
        });
        await route.fulfill({
          status: 404,
          contentType: 'application/json',
          body: JSON.stringify({ error: 'E2E_STRICT: schema 缺' }),
        });
        return;
      }
      if (replyProblem) recordViolation(page, replyProblem);
      const bodySchemaId = schemaAliasMap.get(schemaFile);
      const hasBodyDef =
        bodySchemaId !== undefined && getStrictAjv().getSchema(`${bodySchemaId}#/$defs/body`) !== undefined;
      if (hasBodyDef) {
        const bodyProblem = checkStrict(`${schemaFile}#/$defs/body`, body ?? {});
        if (bodyProblem) {
          recordViolation(page, {
            kind: '请求体不合',
            detail: `POST ${pathname} ${bodyProblem.detail}`,
          });
        }
      } else if (postData) {
        recordViolation(page, {
          kind: 'schema 缺',
          detail: `POST ${pathname} 带了请求体，但 ${schemaFile} 没有 $defs.body`,
        });
      }
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(reply),
      });
      return;
    }

    if (method === 'POST') {
      const actionName = pathname.replace('/api/', '');
      const defaultReply = { ok: true };
      try {
        validateSchema(`actions/${actionName.replace(/\//g, '-')}.schema.json`, defaultReply);
      } catch {
        // 若无对应 schema 则忽略
      }
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(defaultReply),
      });
      return;
    }

    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({}),
    });
  });

  return backend;
}

export interface MockEndpointReplies {
  count: () => number;
  urls: () => string[];
  requests: RecordedRequest[];
  bodies: () => unknown[];
}

/**
 * 拦截特定端点并按顺序返回数据
 */
export async function mockEndpoint(
  page: Page,
  urlPattern: string | RegExp,
  responses: unknown[] | unknown,
  opts: MockOptions = {},
): Promise<MockEndpointReplies> {
  const strict = opts.strict ?? strictForCurrentTest();
  if (strict) {
    strictState(page).endpoints.push(typeof urlPattern === 'string' ? globToRegExp(urlPattern) : urlPattern);
  }
  const replyList = Array.isArray(responses) ? [...responses] : [responses];
  let callIndex = 0;
  const requests: RecordedRequest[] = [];

  const replies: MockEndpointReplies = {
    count: () => requests.length,
    urls: () => requests.map((r) => r.url),
    requests,
    bodies: () => requests.map((r) => r.body),
  };

  await internalRoute(page, urlPattern, async (route: Route, request: PlaywrightRequest) => {
    const url = request.url();
    const method = request.method();
    let body: unknown = null;
    const postData = request.postData();
    if (postData) {
      try {
        body = JSON.parse(postData);
      } catch {
        body = postData;
      }
    }

    requests.push({
      method,
      url,
      body,
      headers: request.headers(),
      timestamp: Date.now(),
    });

    const respIndex = Math.min(callIndex++, replyList.length - 1);
    const currentResp = replyList[respIndex];

    const pathname = new URL(url).pathname;
    const actionName = pathname.replace('/api/', '').replace(/\//g, '-');
    // 回包按方法找格式说明：GET 看 endpoints/，POST 看 actions/（同 phenomena fixtures.ts 主路由的规矩）
    const schemaFile = method === 'POST'
      ? `actions/${actionName}.schema.json`
      : `endpoints/${actionName}.schema.json`;
    if (strict) {
      const problem = checkStrict(schemaFile, currentResp);
      if (problem) recordViolation(page, { kind: problem.kind, detail: `${method} ${pathname} ${problem.detail}` });
    } else if (currentResp && typeof currentResp === 'object') {
      try {
        validateSchema(schemaFile, currentResp);
      } catch (e) {
        try {
          validateSchema(`${actionName}.schema.json`, currentResp);
        } catch {
          throw e;
        }
      }
    }

    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(currentResp),
    });
  });

  return replies;
}

export const test = baseTest.extend<{
  mockBoard: (
    scene: string | ScenarioFile | Record<string, unknown>,
    opts?: MockBoardOptions,
  ) => Promise<MockBackend>;
  strictGuard: void;
}>({
  mockBoard: async ({ page }, use) => {
    await use((scene, opts) => mockBoard(page, scene, opts));
  },
  // 用例结束时：严格模式记下过违规（没登记的请求等）就让用例失败
  strictGuard: [
    async ({ page }, use) => {
      const st = strictState(page);
      st.guarded = true;
      watchRoutes(page);
      await use();
      throwIfStrictViolations(page);
    },
    { auto: true },
  ],
});
