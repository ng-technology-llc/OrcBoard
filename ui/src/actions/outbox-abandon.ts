import { outboxAbandon, type OutboxAbandonParams } from '../api/endpoints/outbox-abandon';
import type { ApiOutboxAbandon } from '../api/gen/actions/outbox-abandon';
import { makeAction } from './types';

/** 「不发了」：放弃不确定或未送达的话。只经 api/endpoints/ 发请求。 */
export const outboxAbandonAction = makeAction<OutboxAbandonParams, ApiOutboxAbandon>({
  id: 'outbox-abandon',
  endpoint: '/api/outbox-abandon',
  localOnly: false,
  sends: false,
  hasSideEffect: true,
  run: (params) => outboxAbandon(params),
});

export default outboxAbandonAction;
