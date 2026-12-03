/**
 * 窄屏「更多」：底部面板（ui/Sheet.tsx，和其他面板同一个部件，#1661）
 *
 * 规范：docs/design/rules.md「部件」表的「底部面板」「分组列表」；docs/design/shell.md「更多」。
 * - 一组分组列表：工单、CI 队列、存储清理、远程机器、角色与模型、模型设置，每行前面线条图标、行尾 ›（「深色」已去掉，#1628）
 * - 打开时焦点在第一项；Tab 不跑出面板（Sheet 的焦点圈）；Esc、关闭键、点遮罩、向下拖都能关，关后焦点回「更多」
 * - 选了页面或弹层就关掉面板；从这里打开的存储清理、远程机器、模型设置关掉后焦点回「更多」（经 OverlayHost 的 handOverlayOpener）
 *
 * 外壳只在开着时挂载它，关上即卸载；Sheet 自己的关后归还焦点要它留在页面上才跑，所以这里在卸载时自己还。
 *
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import { useEffect, useRef } from "react";
import { useUsage } from "../api/endpoints/usage";
import { visibleTools } from "../model/usage";
import { Text } from "../parts/Text";
import { Sheet } from "../ui/Sheet";
import { handOverlayOpener } from "./OverlayHost";
import { UsageStrip } from "./UsageStrip";

export interface MoreDialogProps {
  isOpen: boolean;
  onClose: () => void;
  openerEl?: HTMLElement | null;
  onNavigate?: (path: string) => void;
  onOpenResources?: () => void;
  onOpenModels?: () => void;
}

/** 行前的线条图标（和侧栏 app/Rail.tsx 同一套画法），颜色跟灰字走；装饰性，名字在行的字里 */
const ICONS = {
  usage: "M4 19h16M7 16v-5M12 16V7M17 16v-8",
  issues:
    "M8 6h12M8 12h12M8 18h12M3.2 6a.8.8 0 1 0 1.6 0a.8.8 0 1 0-1.6 0M3.2 12a.8.8 0 1 0 1.6 0a.8.8 0 1 0-1.6 0M3.2 18a.8.8 0 1 0 1.6 0a.8.8 0 1 0-1.6 0",
  ci: "M4 12a8 8 0 0 1 13.7-5.6L20 9M20 4v5h-5M20 12a8 8 0 0 1-13.7 5.6L4 15M4 20v-5h5",
  resources:
    "M6.5 5h11a3 3 0 0 1 3 3v8a3 3 0 0 1-3 3h-11a3 3 0 0 1-3-3V8a3 3 0 0 1 3-3zM3.5 13h17M15.6 16a.9.9 0 1 0 1.8 0a.9.9 0 1 0-1.8 0",
  machines: "M5 4.5h14a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-8a2 2 0 0 1 2-2zM8.5 20h7M12 16.5V20",
  roles: "M9 5a3 3 0 1 0 0 6a3 3 0 1 0 0-6zM3 19a6 6 0 0 1 12 0M16 5.5a2.5 2.5 0 0 1 0 5M18 13.5a5 5 0 0 1 3 4.5",
  models:
    "M4 7h10M18 7h2M4 17h4M12 17h8M14 7a2 2 0 1 0 4 0a2 2 0 1 0-4 0M8 17a2 2 0 1 0 4 0a2 2 0 1 0-4 0",
} as const;

type Entry = keyof typeof ICONS;

/** 六项依次；页面项给地址，弹层项（存储清理、远程机器、模型设置）也有地址 #<弹层 id> */
const ENTRIES: readonly { key: Exclude<Entry, "usage">; label: string; path: string }[] = [
  { key: "issues", label: "工单", path: "#issues" },
  { key: "ci", label: "CI 队列", path: "#ci" },
  { key: "resources", label: "存储清理", path: "#resources" },
  { key: "machines", label: "远程机器", path: "#machines" },
  { key: "roles", label: "角色与模型", path: "#roles" },
  { key: "models", label: "模型设置", path: "#models" },
];

function EntryIcon({ name }: { name: Entry }) {
  return (
    <svg
      viewBox="0 0 24 24"
      width="22"
      height="22"
      aria-hidden="true"
      focusable="false"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.8}
      strokeLinecap="round"
      strokeLinejoin="round"
      style={{ flex: "none", color: "var(--ink-2, #4D4943)" }}
    >
      <path d={ICONS[name]} />
    </svg>
  );
}

interface MoreListProps {
  onPick: (key: Entry, path: string) => void;
}

/**
 * 面板里的分组列表。放在面板内容里面：它的挂载效果先于面板焦点圈的挂载效果跑，
 * 焦点先落到第一项，焦点圈见焦点已在面板里就不再把它挪到关闭键上。
 */
function MoreList({ onPick }: MoreListProps) {
  const { data } = useUsage({ enabled: false });
  const hasUsage = visibleTools(data).length > 0;
  const firstRef = useRef<HTMLButtonElement | null>(null);
  useEffect(() => {
    firstRef.current?.focus();
  }, []);

  return (
    <div data-more-dialog="true">
      <nav aria-label="更多选项">
        <ul className="group">
          {hasUsage && (
            <li key="usage">
              <button
                ref={firstRef}
                type="button"
                className="group-row"
                data-entry="usage"
                onClick={() => onPick("usage", "#usage")}
              >
                <EntryIcon name="usage" />
                <span className="group-row__main">
                  <span className="group-row__title">
                    <Text>模型用量</Text>
                  </span>
                  <UsageStrip variant="drawer" />
                </span>
                <span className="group-row__end" aria-hidden="true">
                  ›
                </span>
              </button>
            </li>
          )}
          {ENTRIES.map((entry, index) => (
            <li key={entry.key}>
              <button
                ref={!hasUsage && index === 0 ? firstRef : undefined}
                type="button"
                className="group-row"
                data-entry={entry.key}
                onClick={() => onPick(entry.key, entry.path)}
              >
                <EntryIcon name={entry.key} />
                <span className="group-row__main">
                  <Text>{entry.label}</Text>
                </span>
                <span className="group-row__end" aria-hidden="true">
                  ›
                </span>
              </button>
            </li>
          ))}
        </ul>
      </nav>
    </div>
  );
}

export function MoreDialog({
  isOpen,
  onClose,
  openerEl,
  onNavigate,
  onOpenResources,
  onOpenModels,
}: MoreDialogProps) {
  // 选了一项（换页或开弹层）时不在卸载时把焦点还给「更多」：换页由页面接焦点，弹层关后由 OverlayHost 还
  const pickedRef = useRef(false);
  const openerRef = useRef(openerEl);
  openerRef.current = openerEl;

  // 开发版 StrictMode 会假卸载一次再挂上：推迟的那一拍里看它是不是真卸掉了，假卸载不还焦点
  const mountedRef = useRef(false);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (pickedRef.current) return;
      const opener = openerRef.current;
      // 卸载时面板的焦点圈才撤；推迟一拍，等它自己的收尾结束，不然焦点会被拉回去
      setTimeout(() => {
        if (!mountedRef.current && opener && opener.isConnected) opener.focus();
      }, 0);
    };
  }, []);

  function handlePick(key: Entry, path: string) {
    pickedRef.current = true;
    if (key === "usage" || key === "resources" || key === "machines" || key === "models") {
      // 这一项随面板一起卸掉，弹层关后没处可还；告诉宿主：这个弹层关后焦点回「更多」
      handOverlayOpener(openerRef.current ?? null);
    }
    onClose();
    if (key === "resources" && onOpenResources) {
      onOpenResources();
      return;
    }
    if (key === "models" && onOpenModels) {
      onOpenModels();
      return;
    }
    if (onNavigate) onNavigate(path);
    else if (typeof window !== "undefined") window.location.hash = path;
  }

  return (
    <Sheet
      open={isOpen}
      onOpenChange={(next) => {
        if (!next) onClose();
      }}
      title="更多"
      className="more-sheet"
    >
      <MoreList onPick={handlePick} />
    </Sheet>
  );
}

export default MoreDialog;
