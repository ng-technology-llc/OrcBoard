import { useState, type JSX } from 'react';
import { Text } from '../../parts/Text';
import { Segmented } from '../../ui/Segmented';
import { spaceText } from '../../model/text';
import {
  ALWAYS_LABEL_GROUPS,
  PROGRESS_ORDER,
  PROGRESS_WORD,
  labelOptions,
  progressCounts,
  projectOptions,
  type IssueFilters as Filters,
  type IssueRecord,
  type Progress,
} from './model';

export interface IssueFiltersProps {
  filters: Filters;
  /** 当前视图（未关闭或近 7 天关闭）下的全部工单，不含筛选 */
  base: IssueRecord[];
  boardProjects: { id: string; label: string; name: string }[];
  /** 宽屏用下拉框选项目，窄屏用横滑栏；也决定分段控件画在白卡上还是页面底上 */
  wide: boolean;
  onChange: (next: Filters) => void;
}

function toggle<T>(list: T[], value: T): T[] {
  return list.includes(value) ? list.filter((v) => v !== value) : [...list, value];
}

export function IssueFilters(props: IssueFiltersProps): JSX.Element {
  const { filters, base, boardProjects, wide, onChange } = props;
  const [moreLabels, setMoreLabels] = useState(false);

  const progressKeys: Progress[] = filters.closed ? ['closed'] : PROGRESS_ORDER.filter((p) => p !== 'closed');
  const counts = progressCounts(base, filters);
  const projects = projectOptions(base, filters, boardProjects);
  const labelGroups = labelOptions(base, filters);

  return (
    <div className="issue-filters" data-testid="issue-filters">
      {/* 视图：未关闭／近 7 天关闭，分段控件（#1658）；面板在宽屏是白卡、窄屏是页面底，胶囊底跟着深一档 */}
      <Segmented<'open' | 'closed'>
        ariaLabel="视图"
        on={wide ? 'surface' : 'canvas'}
        className="issue-filters__view"
        value={filters.closed ? 'closed' : 'open'}
        options={[
          { value: 'open', label: '未关闭' },
          { value: 'closed', label: '近 7 天关闭' },
        ]}
        onChange={(v) =>
          onChange(
            v === 'closed'
              ? { ...filters, closed: true }
              : { ...filters, closed: false, progress: filters.progress.filter((p) => p !== 'closed') },
          )
        }
      />

      <div className="issue-filters__group">
        <span className="issue-filters__label">进度</span>
        <div className="issue-strip" data-hscroll={wide ? undefined : 'progress'}>
          {progressKeys.map((p) => (
            <button
              key={p}
              type="button"
              className={`issue-chip issue-chip--${p}`}
              aria-pressed={filters.progress.includes(p)}
              data-facet="progress"
              data-value={p}
              onClick={() => onChange({ ...filters, progress: toggle(filters.progress, p) })}
            >
              <span className="issue-chip__name">{PROGRESS_WORD[p]}</span>
              <span className="issue-filter-count">{`${counts[p]}`}</span>
            </button>
          ))}
        </div>
      </div>

      <div className="issue-filters__group">
        <span className="issue-filters__label">项目</span>
        {wide ? (
          <select
            id="issues-project"
            className="issue-select"
            aria-label="项目"
            value={filters.projects[0] ?? ''}
            onChange={(e) => onChange({ ...filters, projects: e.target.value ? [e.target.value] : [] })}
          >
            <option value="">全部项目</option>
            {projects.map((p) => (
              <option key={p.ws} value={p.ws}>
                {spaceText(`${p.label} · ${p.count} 项`)}
              </option>
            ))}
          </select>
        ) : (
          <div className="issue-strip" data-hscroll="projects">
            {projects.map((p) => {
              const on = filters.projects.includes(p.ws);
              return (
                <button
                  key={p.ws}
                  type="button"
                  className="issue-chip"
                  aria-pressed={on}
                  data-facet="projects"
                  data-value={p.ws}
                  onClick={() => onChange({ ...filters, projects: on ? [] : [p.ws] })}
                >
                  <span className="issue-chip__name">
                    <Text>{p.label}</Text>
                  </span>
                  <span className="issue-filter-count">{`${p.count}`}</span>
                </button>
              );
            })}
          </div>
        )}
      </div>

      {labelGroups.map((g) => {
        const visible = ALWAYS_LABEL_GROUPS.includes(g.group) || moreLabels || g.items.some((i) => i.selected);
        if (!visible) return null;
        return (
          <div className="issue-filters__group" key={g.group} data-label-group={g.group}>
            <span className="issue-filters__label">{g.group}</span>
            {g.items.map((item) => (
              <button
                key={item.label}
                type="button"
                className="issue-filter-row"
                aria-pressed={item.selected}
                data-facet="labels"
                data-value={item.label}
                onClick={() => onChange({ ...filters, labels: toggle(filters.labels, item.label) })}
              >
                <span className="issue-filter-name">
                  <Text>{item.label}</Text>
                </span>
                <span className="issue-filter-count">{`${item.count}`}</span>
              </button>
            ))}
          </div>
        );
      })}
      {labelGroups.some((g) => !ALWAYS_LABEL_GROUPS.includes(g.group)) ? (
        <button type="button" className="issue-more" aria-expanded={moreLabels} onClick={() => setMoreLabels((v) => !v)}>
          {moreLabels ? '收起其他标签 ▴' : '更多标签 ▾'}
        </button>
      ) : null}
    </div>
  );
}

export default IssueFilters;
