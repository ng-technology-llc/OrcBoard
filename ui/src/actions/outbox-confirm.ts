import { outboxConfirm, type OutboxConfirmParams } from '../api/endpoints/outbox-confirm';
import type { ApiOutboxConfirm } from '../api/gen/actions/outbox-confirm';
import { makeAction } from './types';

/** 「领队收到了」：Owner 确认不确定的话已送到，记已送达。只经 api/endpoints/ 发请求。 */
export const outboxConfirmAction = makeAction<OutboxConfirmParams, ApiOutboxConfirm>({
  id: 'outbox-confirm',
  endpoint: '/api/outbox-confirm',
  localOnly: false,
  sends: false,
  hasSideEffect: true,
  run: (params) => outboxConfirm(params),
});

export default outboxConfirmAction;
