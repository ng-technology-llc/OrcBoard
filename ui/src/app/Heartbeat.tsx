/**
 * 心跳展示与全局状态横幅
 *
 * 规范：照 S05 验收标准：
 * - 正常更新：宽屏「看板 N 秒前更新」，窄屏「N 秒前更新」（#1635：心跳在页名下自成一行，不用再缩短）
 * - 第一次取到看板数据之前：「正在获取看板数据」，不亮脉冲圆点、不写「N 秒前」（#1529）
 * - 活跃脉冲圆点，辅助灰（--ink-2）
 * - 15秒/45秒陈旧加粗；冷启动「看板启动不久，正在获取后台数据（已 N 秒）」
 * - 断线时黑底白字吸顶横幅与心跳文案统一「无法连接看板服务 · 以下为 HH:MM:SS 的旧数据」；一次都没取到数据就断线时没有旧数据，只写「无法连接看板服务」（#1530）
 * - ui_publish 失败常驻「新页面这次没编过，还在用上一版」与错误尾巴
 * - AI 整理失败（infer.error 有值）：心跳后面并列琥珀色「▲ AI 整理失败」，点开或悬停看原因原文；断线时不写
 *
 * 不变式：画面不直接读 /api/health，只经外壳。
 * 除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import { useState, useEffect } from 'react';
import type { Board } from '../api/types';
import { clock } from '../model/time';

export interface HeartbeatProps {
  board?: Board;
  isDisconnected?: boolean;
  isMobile?: boolean;
  renderError?: string | null;
  readonly?: boolean;
  isRemote?: boolean;
}

export function formatTimeHHMMSS(date: Date): string {
  return clock(date, undefined, { seconds: true });
}

/**
 * 断线时的句子（横幅和心跳共用）。hasData 为假就是一次都没取到过数据（react-query 断线时保留上一次的数据），
 * 没有旧数据可标时间，只写断线本身（#1530）。
 */
export function disconnectedText(hasData: boolean, lastUpdatedDate: Date | null): string {
  if (!hasData) return '无法连接看板服务';
  const timeStr = lastUpdatedDate ? formatTimeHHMMSS(lastUpdatedDate) : '00:00:00';
  return `无法连接看板服务 · 以下为 ${timeStr} 的旧数据`;
}

function computeBaseHeartbeatText(options: {
  board?: Board;
  isDisconnected?: boolean;
  isMobile?: boolean;
  lastUpdatedDate?: Date | null;
}): { text: string; isStale: boolean; showPulse: boolean } {
  const { board, isDisconnected, isMobile, lastUpdatedDate } = options;

  if (isDisconnected) {
    return {
      text: disconnectedText(board !== undefined, lastUpdatedDate ?? null),
      isStale: true,
      showPulse: false,
    };
  }

  // 第一次取到看板数据之前：没有数据，就不写「N 秒前更新」（那是假的时效），只写一行正在获取（#1529）
  if (board === undefined) {
    return {
      text: '正在获取看板数据',
      isStale: false,
      showPulse: false,
    };
  }

  // 冷启动判定
  if (board?.started_seconds !== undefined && board.started_seconds < 30 && (!board.updated_seconds || board.updated_seconds === 0)) {
    return {
      text: `看板启动不久，正在获取后台数据（已 ${board.started_seconds} 秒）`,
      isStale: false,
      showPulse: true,
    };
  }

  const rawSeconds = board?.updated_seconds ?? 2;
  const seconds = Math.floor(rawSeconds);

  // 后台采集超数分钟未完成判定
  if (seconds >= 120) {
    const mins = Math.floor(seconds / 60);
    return {
      text: `后台数据已 ${mins} 分钟未更新`,
      isStale: true,
      showPulse: false,
    };
  }

  // GitHub 获取失败并列展示
  const ghFailed = board?.github && Object.values(board.github.checked || {}).filter((v) => v === false).length;
  if (ghFailed && ghFailed > 0) {
    return {
      text: `看板数据已 ${seconds} 秒未更新 · GitHub 有 ${ghFailed} 个项目无法获取`,
      isStale: true,
      showPulse: false,
    };
  }

  if (seconds >= 15) {
    return {
      text: `看板数据已 ${seconds} 秒未更新`,
      isStale: true,
      showPulse: false,
    };
  }

  if (isMobile) {
    return {
      text: `${seconds} 秒前更新`,
      isStale: false,
      showPulse: true,
    };
  }

  return {
    text: `看板 ${seconds} 秒前更新`,
    isStale: false,
    showPulse: true,
  };
}

/** 服务端给的 herdr_state：missing / not_running / error 都是 Herdr 这边不可用；stopped 是旧写法 */
const HERDR_DOWN_STATES: ReadonlySet<string> = new Set(['not_running', 'missing', 'stopped']);

export function isHerdrDown(board?: Board): boolean {
  return typeof board?.herdr_state === 'string' && HERDR_DOWN_STATES.has(board.herdr_state);
}

/** 采集本身出错（不是 Herdr 的问题）：服务端带着 error，且没有 herdr_state */
export function isCollectError(board?: Board): boolean {
  return !board?.herdr_state && typeof board?.error === 'string' && board.error !== '';
}

/**
 * 心跳句子：在更新时间的句子后并列写出问题（断线时不写，断线句子自成一句）。
 * problem 为真时用琥珀色异常样式（B-shell-230、B-shell-236）。
 */
export function computeHeartbeatText(options: {
  board?: Board;
  isDisconnected?: boolean;
  isMobile?: boolean;
  lastUpdatedDate?: Date | null;
}): { text: string; isStale: boolean; showPulse: boolean; problem: boolean } {
  const base = computeBaseHeartbeatText(options);
  if (options.isDisconnected) return { ...base, problem: false };
  const board = options.board;
  let note = '';
  if (isHerdrDown(board)) note = 'Herdr 还没启动'; // copy-ok: 验收判据原文
  else if (board?.herdr_state === 'error') note = 'Herdr 读取失败';
  else if (isCollectError(board)) note = '读取数据出错';
  if (!note) return { ...base, problem: false };
  return { text: `${base.text} · ${note}`, isStale: true, showPulse: false, problem: true };
}

function checkRemote(b: unknown): boolean {
  if (!b || typeof b !== 'object') return false;
  if ('remote' in b && b.remote === true) return true;
  if ('access' in b && b.access && typeof b.access === 'object' && 'remote' in b.access && b.access.remote === true) {
    return true;
  }
  return false;
}

function checkReadonly(b: unknown): boolean {
  if (!b || typeof b !== 'object') return false;
  if ('readonly' in b && b.readonly === true) return true;
  return false;
}

/**
 * AI 整理的错误原文（旧页面读的 infer.error）。没有错误、或断线时是空串：断线时写的是旧数据，和其他问题一样不写。
 */
export function aiIntegrationError(board?: Board, isDisconnected = false): string {
  if (isDisconnected) return '';
  const error = board?.infer?.error;
  return typeof error === 'string' ? error : '';
}

export function HeartbeatText({
  board,
  isDisconnected = false,
  isMobile = false,
  readonly,
  isRemote,
}: HeartbeatProps) {
  const [lastDate, setLastDate] = useState<Date | null>(() => new Date());

  useEffect(() => {
    if (!isDisconnected && board) {
      setLastDate(new Date());
    }
  }, [board, isDisconnected]);

  const { text, isStale, showPulse, problem } = computeHeartbeatText({
    board,
    isDisconnected,
    isMobile,
    lastUpdatedDate: lastDate,
  });

  const showReadonly = readonly ?? checkReadonly(board);
  const showRemote = isRemote ?? checkRemote(board);
  const aiError = aiIntegrationError(board, isDisconnected);

  return (
    <div
      data-testid="heartbeat-text"
      style={{
        display: 'inline-flex',
        flexWrap: 'wrap',
        alignItems: 'center',
        gap: '8px',
        fontSize: '15px',
        color: problem ? 'var(--amber, #855F00)' : 'var(--ink-2, #666666)',
        fontWeight: isStale ? 600 : 400,
      }}
    >
      {showPulse && (
        <span
          data-pulse-dot="true"
          style={{
            display: 'inline-block',
            width: '8px',
            height: '8px',
            borderRadius: '50%',
            background: 'var(--green, #2e7d32)',
          }}
        />
      )}
      <span className="heartbeat-label">{text}</span>
      {aiError !== '' && (
        // copy-ok: 验收判据原文「▲ AI 整理失败」
        <details data-ai-failure="true" style={{ maxWidth: '100%', color: 'var(--amber, #855F00)', fontWeight: 600 }}>
          <summary title={aiError} style={{ cursor: 'pointer' }}>▲ AI 整理失败</summary>
          <span
            data-ai-failure-reason="true"
            style={{
              display: 'block',
              marginTop: '4px',
              fontWeight: 400,
              color: 'var(--ink, #111111)',
              whiteSpace: 'pre-wrap',
              overflowWrap: 'anywhere',
            }}
          >
            {aiError}
          </span>
        </details>
      )}
      {showReadonly && (
        <span
          data-readonly-badge="true"
          style={{
            padding: '2px 6px',
            fontSize: '15px',
            fontWeight: 500,
            borderRadius: '4px',
            background: 'var(--wash, #f0f0f0)',
            color: 'var(--ink-2, #666666)',
          }}
        >
          只读
        </span>
      )}
      {showRemote && (
        <span
          data-remote-badge="true"
          style={{
            padding: '2px 6px',
            fontSize: '15px',
            fontWeight: 500,
            borderRadius: '4px',
            background: 'var(--wash, #f0f0f0)',
            color: 'var(--ink-2, #666666)',
          }}
        >
          远程
        </span>
      )}
    </div>
  );
}

export function HeartbeatBanner({
  board,
  isDisconnected = false,
  renderError = null,
}: HeartbeatProps) {
  const [lastDate, setLastDate] = useState<Date | null>(() => new Date());

  useEffect(() => {
    if (!isDisconnected && board) {
      setLastDate(new Date());
    }
  }, [board, isDisconnected]);

  // 1. 页面渲染出错横幅（B-shell-031）
  if (renderError) {
    return (
      <div data-banner="render-error" className="shell-banner shell-banner--error">
        页面显示出错：{renderError}
      </div>
    );
  }

  // 2. 断线横幅（反色黑底白字 B-shell-018, B-shell-025）
  if (isDisconnected) {
    return (
      <div data-banner="disconnected" className="shell-banner shell-banner--offline">
        {disconnectedText(board !== undefined, lastDate)}
      </div>
    );
  }

  // 3. 构建未通过提示横幅（ui_publish.state === 'failed'）
  const uiPublish = board?.ui_publish;
  if (uiPublish && uiPublish.state === 'failed') {
    return (
      <div data-banner="ui-publish-failed" className="shell-banner shell-banner--publish">
        <span>新页面这次没编过，还在用上一版</span>
        {uiPublish.error_tail && (
          <details className="shell-banner__tail">
            <summary>查看错误尾巴</summary>
            <pre>{uiPublish.error_tail}</pre>
          </details>
        )}
      </div>
    );
  }

  return null;
}

export default HeartbeatText;
