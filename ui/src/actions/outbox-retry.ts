import { outboxRetry, type OutboxRetryParams } from '../api/endpoints/outbox-retry';
import type { ApiOutboxRetry } from '../api/gen/actions/outbox-retry';
import { makeAction } from './types';

/** 「再发一次」：把不确定或未送达的话重新排队，生成新条目并记下原条目；同一条重复点只出一条。只经 api/endpoints/ 发请求。 */
export const outboxRetryAction = makeAction<OutboxRetryParams, ApiOutboxRetry>({
  id: 'outbox-retry',
  endpoint: '/api/outbox-retry',
  localOnly: false,
  sends: false,
  hasSideEffect: true,
  run: (params) => outboxRetry(params),
});

export default outboxRetryAction;
