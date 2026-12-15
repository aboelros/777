/**
 * Persona Studio API Service.
 * Connects frontend to tenant-scoped Persona Engine endpoints.
 */

import { apiRequest } from './core.js';

export const persona = {
  get: (projectId) =>
    apiRequest(`/api/v1/persona?project_id=${projectId}`),

  saveDraft: (projectId, draftData) =>
    apiRequest(`/api/v1/persona/draft?project_id=${projectId}`, {
      method: 'PUT',
      body: JSON.stringify(draftData),
    }),

  publish: (projectId, changeSummary, expectedVersionLock) =>
    apiRequest(`/api/v1/persona/publish?project_id=${projectId}`, {
      method: 'POST',
      body: JSON.stringify({
        change_summary: changeSummary,
        expected_version_lock: expectedVersionLock,
      }),
    }),

  listVersions: (projectId) =>
    apiRequest(`/api/v1/persona/versions?project_id=${projectId}`),

  rollback: (projectId, targetVersionNumber) =>
    apiRequest(`/api/v1/persona/rollback?project_id=${projectId}`, {
      method: 'POST',
      body: JSON.stringify({
        target_version_number: targetVersionNumber,
      }),
    }),

  preview: (projectId, previewData) =>
    apiRequest(`/api/v1/persona/preview?project_id=${projectId}`, {
      method: 'POST',
      body: JSON.stringify(previewData),
    }),
};

export default persona;
