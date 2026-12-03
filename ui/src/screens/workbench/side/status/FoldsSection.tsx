import React, { useState } from 'react';
import type { Project } from '../../../../api/types';
import { getLeadNotice, isWorkspaceNameShown } from '../../../../api/guards';
import { Text } from '../../../../parts/Text';
import { RequestsFolds } from '../requests/RequestsBlock';

interface FoldsSectionProps {
  project?: Project;
  /** 只留一个折叠项（手机「工人」页签只要「领队状况」，#1189）；不给就是右栏的全部折起项 */
  only?: 'lead-status';
  /** 工作台的工作区（你交代的事各段的展开状态按它存）；手机那份不给，不列这几段 */
  ws?: string;
}

const STORAGE_FOLDS_KEY = 'orcboard.wbStatusFolds';

interface FoldConfig {
  id: string;
  renderLabel: (arrow: string) => React.ReactNode;
  body?: React.ReactNode;
}

function readStoredFolds(): Record<string, boolean> {
  try {
    const raw = localStorage.getItem(STORAGE_FOLDS_KEY);
    return raw ? JSON.parse(raw) : {};
  } catch {
    return {};
  }
}

function writeStoredFolds(val: Record<string, boolean>): void {
  try {
    localStorage.setItem(STORAGE_FOLDS_KEY, JSON.stringify(val));
  } catch {
    // 容错
  }
}

export const FoldsSection: React.FC<FoldsSectionProps> = ({ project, only, ws }) => {
  const [expanded, setExpanded] = useState<Record<string, boolean>>(() => readStoredFolds());

  const toggleFold = (id: string) => {
    setExpanded((prev) => {
      const next = { ...prev, [id]: !prev[id] };
      writeStoredFolds(next);
      return next;
    });
  };

  const isRenamedWorkspace = isWorkspaceNameShown(project);

  const seatNotice = getLeadNotice(project?.lead);

  // 「领队状况」没有数量，一直显示
  const foldConfigs: FoldConfig[] = [
    {
      id: 'lead-status',
      renderLabel: (arrow: string) => (
        <>
          <span className="fold-label ls-fold-t">领队状况</span> <span className="fold-arrow">{arrow}</span>
        </>
      ),
      body: (
        <div className="lead-status-body" style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
          {isRenamedWorkspace && (
            <div className="ls-t">
              <span className="fold-key" style={{ marginRight: '8px' }}>
                Herdr 工作区名
              </span>
              <span className="fold-val">
                <Text>{project?.label || 'Herdr 工作区名'}</Text>
              </span>
            </div>
          )}

          {seatNotice && (
            <div className="ls-t">
              <span className="fold-key" style={{ marginRight: '8px' }}>
                提示
              </span>
              <span className="fold-val">
                <Text>{seatNotice}</Text>
              </span>
            </div>
          )}

          <div className="ls-sub">领队运行状况良好</div>
        </div>
      ),
    },
  ];

  const shownConfigs = only ? foldConfigs.filter((cfg) => cfg.id === only) : foldConfigs;

  return (
    <section
      className="lp-asks-folds lp-bench-folds"
      data-lead-block="folds"
      aria-label="其余折起"
    >
      {/* 你交代的事的几段（暂无工人、排队中、未安排、你交代的事已完成）折成一行，点开才列项；排在领队状况前面 */}
      {!only && ws !== undefined ? <RequestsFolds ws={ws} /> : null}
      {shownConfigs.map((cfg) => {
        const isExp = Boolean(expanded[cfg.id]);
        const arrow = isExp ? '▾' : '▸';
        return (
          <div key={cfg.id} className="fold-item">
            <button
              id={`fold-btn-${cfg.id}`}
              type="button"
              className="more-row"
              onClick={(e) => {
                toggleFold(cfg.id);
                e.currentTarget.focus();
              }}
              aria-expanded={isExp}
            >
              {cfg.renderLabel(arrow)}
            </button>
            <div className="fold-body" hidden={!isExp}>
              {cfg.body}
            </div>
          </div>
        );
      })}
    </section>
  );
};
