import { postJSON } from '../api/client';
import type { ApiResourcesCleanStop } from '../api/gen/actions/resources-clean-stop';
import { makeAction } from './types';

export interface ResourcesCleanStopParams {
  [key: string]: unknown;
}

export const resourcesCleanStopAction = makeAction<ResourcesCleanStopParams, ApiResourcesCleanStop>({
  id: 'resources-clean-stop',
  endpoint: '/api/resources/clean/stop',
  localOnly: true,
  sends: false,
  hasSideEffect: true,
  run: (params) => postJSON<ApiResourcesCleanStop>('/api/resources/clean/stop', params),
});

export default resourcesCleanStopAction;
