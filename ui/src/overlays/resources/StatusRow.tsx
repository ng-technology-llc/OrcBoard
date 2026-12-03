/**
 * 对话框顶部的状态行：「HH:MM 检查 · 使用中 N 项未列出」和「重新检查」；
 * 检查或清理在跑时原位写进度；失败写原因、按钮改「重试」。不显示阶段耗时，不显示后台的原始状态。
 * 不变式：没有类型断言（as const 除外）；后台字符串经 parts/Text。
 */

import { clock } from '../../model/time';
import { Text } from '../../parts/Text';
import { Word } from './Bits';
import { useNow } from './hooks';
import { splitItems, TIMED_OUT, usedCount, waitedText } from './resourcesModel';
import { useView } from './viewContext';

function StatusText({ now }: { now: number }): React.JSX.Element {
  const { panel, locked } = useView();
  const { data, stale, loadError } = panel;
  if (!data) {
    if (loadError) return <Text>{`无法读取存储清理：${loadError}`}</Text>;
    return <span>正在读取检查结果</span>;
  }
  if (data.state === 'waiting') return <Word tone="doing">正在等待上一次检查结束</Word>;
  if (data.state === 'cleaning' || (panel.cleaningBusy && locked && data.state !== 'running')) {
    const clean = data.clean;
    const total = clean?.ids.length ?? 0;
    if (!clean || data.state !== 'cleaning') {
      return (
        <>
          <Word tone="doing">正在清理</Word> 已提交，等待服务端开始
        </>
      );
    }
    const where = clean.step === 'audit' || clean.step === '' ? `共 ${total} 项，先重新检查所有工作区，确认仍可清理` : `共 ${total} 项，逐项清理中`;
    return (
      <>
        <Word tone="doing">正在清理</Word> {where} · 已等待 {waitedText(clean.startedAt, now)}
      </>
    );
  }
  if (data.state === 'running' || panel.checking) {
    return (
      <>
        <Word tone="doing">正在检查</Word> 所有工作区，通常需要 1–2 分钟
      </>
    );
  }
  if (stale) return <span>上次检查的结果已失效，先重新检查</span>;
  if (data.state === 'error') {
    const last = data.error.includes(TIMED_OUT) && data.checkedAt !== null ? ` · 上次 ${clock(data.checkedAt)} 检查` : '';
    return <Text>{`检查失败：${data.error || '未知错误'}${last}`}</Text>;
  }
  if (loadError) return <Text>{`无法读取存储清理：${loadError}`}</Text>;
  if (data.checkedAt === null) return <span>检查各项目的工作目录、窗口和容器，约需 2 分钟</span>;
  const used = usedCount(data, splitItems(data.items));
  const missed = data.unchecked.length;
  return <span>{`${clock(data.checkedAt)} 检查 · 使用中 ${used} 项未列出${missed ? ` · 有 ${missed} 类未检查` : ''}`}</span>; // copy-ok: 验收判据原文
}

export function StatusRow({ bannerLine, remote }: { bannerLine: string; remote: boolean }): React.JSX.Element {
  const view = useView();
  const { panel } = view;
  const { data } = panel;
  const cleaning = data?.state === 'cleaning';
  const now = useNow(cleaning);
  const running = data?.state === 'running' || panel.checking;
  const waiting = data?.state === 'waiting';
  const busy = running || waiting || cleaning || panel.cleaningBusy;
  const failed = data?.state === 'error' && !running;
  let label = '重新检查';
  if (failed) label = '重试';
  else if (!data || data.checkedAt === null) label = '检查';
  const disabled = busy || panel.checkBlock !== null || (!data && !panel.loadError);
  return (
    <div className="res-check-row">
      <p className="res-status" role="status">
        <StatusText now={now} />
      </p>
      <div className="res-btns">
        {remote && <span className="res-badge">远程</span>}
        <button type="button" className="res-btn res-btn--main" disabled={disabled} onClick={panel.recheck}>
          {label}
        </button>
        {running && !cleaning && (
          <button type="button" className="res-btn" disabled>
            停止
          </button>
        )}
      </div>
      {bannerLine && (
        <p className="res-note res-offline">
          <Text>{bannerLine}</Text>
        </p>
      )}
      {panel.checkBlock && !bannerLine && (
        <p className="res-note">
          <Text>{panel.checkBlock}</Text>
        </p>
      )}
      {panel.cleanBlock && !bannerLine && (
        <p className="res-note">
          <Text>{panel.cleanBlock}</Text>
        </p>
      )}
    </div>
  );
}
