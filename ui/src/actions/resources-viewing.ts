import { postJSON } from '../api/client';
import type { ApiResourcesViewing } from '../api/gen/actions/resources-viewing';
import { makeAction } from './types';

export interface ResourcesViewingParams {
  [key: string]: unknown;
}

export const resourcesViewingAction = makeAction<ResourcesViewingParams, ApiResourcesViewing>({
  id: 'resources-viewing',
  endpoint: '/api/resources/viewing',
  localOnly: false,
  sends: false,
  hasSideEffect: false,
  run: (params) => postJSON<ApiResourcesViewing>('/api/resources/viewing', params),
});

export default resourcesViewingAction;
