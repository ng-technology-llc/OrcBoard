/**
 * 领队设置的内容：「异常自动转交领队」开关、「置顶到左栏」开关（#1503、#1942）、「领队的模型」及换模型。
 *
 * 1440 页头的「设置 ▾」下拉（LeadHeader）和手机页头「⋯」里的面板（phone/PhoneHeader）放的是同一份，
 * 内容和保存逻辑只写在这里，两边不另写一套（#1355）。
 */

import { useQueryClient } from '@tanstack/react-query';
import { railPinAction } from '../../../actions/rail-pin';
import { useAction } from '../../../actions/useAction';
import { BOARD_QUERY_KEY } from '../../../api/board';
import type { Board } from '../../../api/types';
import { AutoNotifySwitch } from '../../../parts/AutoNotifySwitch';
import { Text } from '../../../parts/Text';
import { ModelName } from '../../../parts/tags';
import { railPinsOf } from '../../../model/rail-order';
import { clock } from '../../../model/time';
import { ModelPicker } from './ModelPicker';
import { type LeadData } from './view';
import './header.css';

export interface LeadSettingsProps {
  board?: Board;
  /** 这位领队的项目 id（即工作区 id），「置顶到左栏」用 */
  ws: string;
  lead: LeadData;
  /** 断线：会失败的动作全部停用 */
  offline: boolean;
  /** 换模型成功后调用（1440 收起下拉，手机收起面板） */
  onModelChosen: () => void;
}

export function LeadSettings({ board, ws, lead, offline, onModelChosen }: LeadSettingsProps) {
  const since = clock(lead.model_since);
  const pinned = railPinsOf(board).includes(ws);
  const queryClient = useQueryClient();
  // 手机上没有左栏，置顶后由这里让看板重新拉取，开关马上跟着变
  const pin = useAction(railPinAction, {
    isOffline: offline,
    device: { remote: board?.access?.remote === true },
    cooldownMs: 0,
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: BOARD_QUERY_KEY });
    },
  });
  return (
    <>
      <AutoNotifySwitch board={board} isDisconnected={offline} />
      <div className="leads-auto" data-rail-pin-block="1">
        <label className="leads-auto__label">
          <input
            type="checkbox"
            role="switch"
            data-rail-pin={pinned ? 'on' : 'off'}
            checked={pinned}
            disabled={pin.disabled || pin.isLoading}
            onChange={(e) => {
              void pin.run({ ws, pinned: e.currentTarget.checked });
            }}
          />
          <Text>置顶到左栏</Text>
        </label>
        {pin.errorMessage ? (
          <p className="leads-auto__hint leads-auto__hint--error" role="alert">
            <Text>{pin.errorMessage}</Text>
          </p>
        ) : null}
      </div>
      <div className="wb-settings-row">
        <span className="wb-settings-label">领队的模型</span>
        <span className="wb-settings-value">
          {lead.model ? <ModelName model={lead.model} /> : null}
          {since ? <span className="wb-settings-since">{` ${since} 起使用`}</span> : null}
        </span>
      </div>
      <ModelPicker
        triggerLabel="更换领队的模型"
        currentName={lead.report?.model ?? lead.model ?? null}
        triggerClassName="wb-link"
        disabled={offline}
        onChosen={onModelChosen}
      />
    </>
  );
}

export default LeadSettings;
