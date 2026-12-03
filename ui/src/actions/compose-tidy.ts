import { postJSON } from '../api/client';
import type { ApiComposeTidy } from '../api/gen/actions/compose-tidy';
import { makeAction } from './types';

export interface ComposeTidyParams {
  pane: string;
  [key: string]: unknown;
}

export const composeTidyAction = makeAction<ComposeTidyParams, ApiComposeTidy>({
  id: 'compose-tidy',
  endpoint: '/api/compose/tidy',
  localOnly: false,
  sends: false,
  hasSideEffect: false,
  run: (params) => postJSON<ApiComposeTidy>('/api/compose/tidy', params),
});

export default composeTidyAction;
