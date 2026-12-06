import { useId, type Ref } from 'react';
import type { Project } from '../../../api/types';
import { TopBarFill } from '../../../ui/TopBarSlots';
import { avatarText } from '../../../model/avatarText';
import { countProjectUnhandled } from '../../../model/counts';
import { doingLine } from '../../../model/progress';
import { StatusWord } from '../../../parts/words';
import { Text } from '../../../parts/Text';
import { CircleButton } from '../../../ui/CircleButton';
import { leadMonitorView } from '../header/view';
import { LEAD_PANEL_TITLE } from '../panel/LeadPanel';
import { leadAttention, type PanelSegment } from '../panel/model';
import styles from './phone.module.css';

interface PhoneHeaderProps {
  project?: Project;
  /** 「工人和需求」面板开着没有（圆按钮的 aria-expanded） */
  panelOpen: boolean;
  onOpenPanel: () => void;
  /** 圆按钮：面板关掉后焦点回到这里 */
  panelButtonRef?: Ref<HTMLButtonElement>;
}

/** 「工人和需求」圆按钮上的图标：22 的清单线条图标，三行每行左边一个小勾、右边一条横线 */
function PanelIcon() {
  return (
    <svg
      viewBox="0 0 22 22"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.8"
      strokeLinecap="round"
      strokeLinejoin="round"
      data-icon="checklist"
      aria-hidden="true"
      focusable="false"
    >
      <path d="M3.5 5.5l1.3 1.4 2.7-2.8M10.5 5.5h8M3.5 11l1.3 1.4 2.7-2.8M10.5 11h8M3.5 16.5l1.3 1.4 2.7-2.8M10.5 16.5h8" />
    </svg>
  );
}

/**
 * 手机聊天页「工人和需求」按钮的状态角标与打开落点：
 * - 有无人处理的异常（N = countProjectUnhandled > 0）：角标写「▲ N」（不把看守程序、上下文算进 N），点开到「需求」段；
 * - 没有无人处理的异常，但看守程序报告问题或未运行、或上下文 > 80：角标只写「▲」，点开直达「领队」段；
 * - 都没有：不出角标，点开到「需求」段。
 */
export function phonePanelAttention(project: Project | undefined): {
  attention: string[];
  badgeText: string | null;
  targetSegment: PanelSegment;
} {
  if (!project) return { attention: [], badgeText: null, targetSegment: 'requests' };
  const attention = leadAttention(project);
  const unhandled = countProjectUnhandled(project);
  const mon = leadMonitorView(project.lead);
  if (unhandled > 0) {
    return { attention, badgeText: `▲ ${unhandled}`, targetSegment: 'requests' };
  }
  if (attention.length > 0) {
    return { attention, badgeText: mon?.level === 'red' ? '●' : '▲', targetSegment: 'lead' }; // copy-ok: 段的标识，不是界面文字
  }
  return { attention, badgeText: null, targetSegment: 'requests' };
}

/**
 * 手机聊天页页头（#1646，样稿 A）：就是外壳的窄屏顶栏，只有一层。
 * 左边圆形返回由顶栏自己放（TopBar，B-shell-136）；中间 36 圆头像、名字、下一行「领队空闲 · N 项进行中（…）」，
 * 右边「工人和需求」圆按钮（#1644）——这两样经 TopBarFill 画进顶栏的位置，面板开关的状态留在这一页。
 * 原来页签下的提示行（看守程序没在跑、上下文过八成、有异常）不再画：有这些情况时圆按钮右上角带白底琥珀角标（「▲ N」或「▲」），
 * 句子在面板「领队」段最上面（panel/LeadSegment）。现状一句也只在「领队」段里（#1642）。
 * 手机上不显示「打开终端」（触屏上打开的是 Mac 上的终端，人不在电脑前看不到）。
 */
export function PhoneHeader({ project, panelOpen, onOpenPanel, panelButtonRef }: PhoneHeaderProps) {
  const attnId = useId();
  if (!project) return null;

  // 名字和外壳顶栏默认写的那份同一个读法（Shell.tsx：name，没有时写编号）
  const name = project.name || project.id;
  // 状态行：数进行中的工单并写出卡在哪一步，与宽屏页头、领队列表同一函数（model/progress 的 doingLine）
  const state = doingLine(project);
  const mon = leadMonitorView(project.lead);
  const { attention, badgeText } = phonePanelAttention(project);
  const hasAttention = attention.length > 0;

  return (
    <TopBarFill
      center={
        <div className="topbar__bench" data-bench-identity="">
          <span className="topbar__avatar" data-initials={avatarText(name)} aria-hidden="true" />
          <div className="topbar__who">
            <h1 data-page-title="true" className="topbar__title">
              {name}
            </h1>
            <div className="topbar__state" data-bench-state="">
              {mon ? (
                <>
                  <StatusWord
                    status={{ tone: mon.tone, mark: mon.mark, word: mon.badge }}
                    data-testid="phone-monitor-status"
                  />
                  {mon.level !== 'normal' && mon.reason ? (
                    <Text>{` · ${mon.reason}`}</Text>
                  ) : null}
                  {' · '}
                </>
              ) : null}
              {state}
            </div>
          </div>
        </div>
      }
      end={
        <>
          <CircleButton
            ref={panelButtonRef}
            className={styles.panelBtn}
            aria-label={LEAD_PANEL_TITLE}
            aria-haspopup="dialog"
            aria-expanded={panelOpen}
            aria-describedby={hasAttention ? attnId : undefined}
            data-attn={hasAttention ? 'true' : undefined}
            data-monitor-level={mon?.level}
            onClick={onOpenPanel}
          >
            <PanelIcon />
            {badgeText ? (
              <span
                className={styles.panelAttn}
                aria-hidden="true"
                style={badgeText === '●' ? { color: 'var(--red)' } : undefined}
              >
                {badgeText}
              </span>
            ) : null}
          </CircleButton>
          {hasAttention ? (
            <span id={attnId} hidden>
              {`要留意：${attention.join(' · ')}`}
            </span>
          ) : null}
        </>
      }
    />
  );
}

export default PhoneHeader;
