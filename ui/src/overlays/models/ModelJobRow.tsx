/**
 * 模型设置里的一项用途：一行「名字 … 当前值 ›」，下面是说明和统计小字（#2356）
 *
 * 选择器是原生 select，透明地铺满那一行（点行就是点它，手机上弹系统选择轮）；停用（断线，#2601 起远程也能选）时行尾只写值、不带「›」。
 * 入参全部来自 /api/models 回包；改了以后在原位写「模型名 · 时刻 起使用」，焦点留在选择器。
 * 不变式：没有类型断言（as const 除外）。
 */

import type { ChangeEvent, CSSProperties } from 'react';
import { Text } from '../../parts/Text';
import {
  groupOptions,
  optionLabel,
  recentFailText,
  sameAsNote,
  statLine,
  type JobView,
  type ModelOption,
} from './modelsText';

export interface SavedNote {
  model: string;
  clock: string;
}

export interface ModelJobRowProps {
  jobKey: string;
  job: JobView;
  defaultId: string;
  disabled: boolean;
  saved?: SavedNote;
  /** 下拉框展示的值（改动中可先于回包显示）。 */
  value: string;
  /** 直连配置还在（回包 direct.configured）：这时 direct_missing 是代理的模型清单里已没有所选模型（#2602）。 */
  directConfigured?: boolean;
  onChoose: (model: string) => void;
}

/** 一项：白块里的一段，项和项之间不画线（#2356） */
const rowStyle: CSSProperties = {
  padding: '0 0 10px',
  minWidth: 0,
};

/** 名字 … 当前值 ›：整行 44 高，透明的 select 铺满它（点行就是点它） */
const lineStyle: CSSProperties = {
  position: 'relative',
  display: 'flex',
  alignItems: 'center',
  gap: '12px',
  minHeight: '44px',
  minWidth: 0,
};

const nameStyle: CSSProperties = {
  flex: '0 0 auto',
  fontSize: '17px',
  fontWeight: 600,
};

/** 当前值：灰字靠右，放不下省略 */
const valueStyle: CSSProperties = {
  flex: '1 1 auto',
  minWidth: 0,
  fontSize: '17px',
  color: '#555555',
  textAlign: 'right',
  whiteSpace: 'nowrap',
  overflow: 'hidden',
  textOverflow: 'ellipsis',
};

const chevronStyle: CSSProperties = {
  flex: '0 0 auto',
  fontSize: '20px',
  lineHeight: 1,
  color: '#555555',
};

const noteStyle: CSSProperties = {
  margin: '0 0 4px',
  fontSize: '15px',
  color: '#555555',
  overflowWrap: 'anywhere',
  // 正文块每行不超过 40 字（docs/design/rules.md「字号与行长」）
  maxWidth: '40em',
};

/** 原生 select 做选择器（手机上弹系统选择轮），不画出来：透明、盖住整行；字号 ≥ 16 免得 iOS 放大 */
const selectStyle: CSSProperties = {
  position: 'absolute',
  top: 0,
  left: 0,
  width: '100%',
  height: '100%',
  minHeight: '44px',
  margin: 0,
  opacity: 0,
  fontSize: '16px',
  cursor: 'pointer',
  boxSizing: 'border-box',
};

const statStyle: CSSProperties = {
  margin: '0',
  fontSize: '15px',
  color: '#555555',
  overflowWrap: 'anywhere',
  maxWidth: '40em',
};

/** 近 24 小时失败提示：琥珀色（浅底上对比度够读） */
const recentFailStyle: CSSProperties = {
  margin: '4px 0 0',
  fontSize: '15px',
  color: '#9a5b00',
  overflowWrap: 'anywhere',
  maxWidth: '40em',
};

export function ModelJobRow({
  jobKey,
  job,
  defaultId,
  disabled,
  saved,
  value,
  onChoose,
  directConfigured = false,
}: ModelJobRowProps) {
  const id = `models-job-${jobKey}`;
  const statId = `${id}-stat`;
  const options = job.available.some((m) => m.id === value)
    ? job.available
    : [{ id: value, provider: '', name: value, avg_seconds: null, failed: 0 }, ...job.available];
  const current = options.find((m) => m.id === value);
  const stat = statLine(current);
  const same = sameAsNote(job.same_as ?? []);
  const defaultMark = value === defaultId ? '默认' : '';
  const currentName = modelNameOf(options, value);
  const savedText = saved ? `${modelNameOf(options, saved.model)} · ${saved.clock} 起使用` : '';
  const recentFail = recentFailText(current);

  return (
    <div data-job={jobKey} style={rowStyle}>
      <div className="models-job-line" style={lineStyle} data-job-line={jobKey}>
        <label htmlFor={id} style={nameStyle}>
          <Text>{job.label}</Text>
        </label>
        <span style={valueStyle} data-job-value={jobKey}>
          {currentName}
        </span>
        {/* 断线时不能改：行尾只写值，不带「›」 */}
        {disabled ? null : (
          <span style={chevronStyle} aria-hidden="true">
            ›
          </span>
        )}
        <select
          id={id}
          className="models-job-select"
          data-job-select={jobKey}
          aria-label={`${job.label}，当前 ${currentName}`}
          aria-describedby={statId}
          value={value}
          disabled={disabled}
          style={selectStyle}
          onChange={(event: ChangeEvent<HTMLSelectElement>) => onChoose(event.target.value)}
        >
          {groupOptions(options).map((g) => (
            <optgroup key={g.group} label={g.group}>
              {g.items.map((m) => (
                <option key={m.id} value={m.id}>
                  {optionLabel(m)}
                </option>
              ))}
            </optgroup>
          ))}
        </select>
      </div>
      <p style={noteStyle}>
        <Text>{job.note}</Text>
      </p>
      {job.direct_missing ? (
        <p style={noteStyle} data-direct-missing="true">
          {directConfigured
            ? '代理上已没有这个模型，目前使用默认模型；代理重新列出后自动改回直连'
            : '直连的配置已不存在，目前使用默认模型；配置恢复后自动改回直连'}
        </p>
      ) : null}
      {same ? (
        <p style={noteStyle} data-fallback-same="true">
          {same}
        </p>
      ) : null}
      <p id={statId} style={statStyle} data-job-stat={jobKey}>
        {[savedText, defaultMark, stat].filter(Boolean).join(' · ')}
      </p>
      {recentFail ? (
        <p style={recentFailStyle} data-recent-failure={jobKey}>
          <Text>{recentFail}</Text>
        </p>
      ) : null}
    </div>
  );
}

function modelNameOf(options: readonly ModelOption[], id: string): string {
  const hit = options.find((m) => m.id === id);
  return hit ? optionLabel(hit) : id;
}
