import { apiRequest } from './core.js';

export const botTraining = {
  getInstructions: async (projectId) => {
    return apiRequest(`/api/v1/bot-training/${projectId}/instructions?active_only=false`);
  },

  createInstruction: async (projectId, data) => {
    return apiRequest(`/api/v1/bot-training/${projectId}/instructions`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  },

  updateInstruction: async (projectId, instructionId, data) => {
    return apiRequest(`/api/v1/bot-training/${projectId}/instructions/${instructionId}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    });
  },

  deleteInstruction: async (projectId, instructionId) => {
    return apiRequest(`/api/v1/bot-training/${projectId}/instructions/${instructionId}`, {
      method: 'DELETE',
    });
  },

  preview: (projectId, data) => apiRequest(`/api/v1/bot-training/${projectId}/preview`, {
    method: 'POST', body: JSON.stringify(data),
  }),

  evaluate: (projectId, channel) => apiRequest(`/api/v1/bot-training/${projectId}/evaluate`, {
    method: 'POST', body: JSON.stringify({ channel }),
  }),


  sources: (projectId, page = 0) =>
    apiRequest(`/api/v1/projects/${projectId}/documents?skip=${page * 20}&limit=20`),

  publish: (projectId, data) => apiRequest(`/api/v1/projects/${projectId}/documents/text`, {
    method: 'POST', body: JSON.stringify(data),
  }),

  withdraw: (projectId, id) => apiRequest(`/api/v1/projects/${projectId}/documents/${id}`, {
    method: 'DELETE',
  }),

  retrieve: (projectId, query) => apiRequest(`/api/v1/projects/${projectId}/retrieve`, {
    method: 'POST', body: JSON.stringify({ query, top_k: 5 }),
  }),

  seedInstructions: async (projectId) => {
    return apiRequest(`/api/v1/bot-training/${projectId}/seed-instructions`, {
      method: 'POST',
    });
  },
};
