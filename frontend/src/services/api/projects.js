import { apiRequest } from './core';

export const projects = {
  list: async () => {
    return apiRequest('/api/v1/projects');
  },

  get: async (id) => {
    return apiRequest(`/api/v1/projects/${id}`);
  },

  create: async (data) => {
    return apiRequest('/api/v1/projects', {
      method: 'POST',
      body: JSON.stringify(data),
    });
  },

  update: async (id, data) => {
    return apiRequest(`/api/v1/projects/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    });
  },

  delete: async (id) => {
    return apiRequest(`/api/v1/projects/${id}`, {
      method: 'DELETE',
    });
  },

  listMembers: async (projectId) => {
    return apiRequest(`/api/v1/projects/${projectId}/members`);
  },

  inbox: () => apiRequest('/api/v1/projects/team/invitations'),
  sent: id => apiRequest(`/api/v1/projects/${id}/invitations`),
  grant: (id, payload) => apiRequest(`/api/v1/projects/${id}/invitations`, {
    method: 'POST', body: JSON.stringify(payload),
  }),
  answer: (id, decision) => apiRequest(`/api/v1/projects/team/invitations/${id}/${decision}`, { method: 'POST' }),
  revoke: (project, id) => apiRequest(`/api/v1/projects/${project}/invitations/${id}`, { method: 'DELETE' }),

  updateMemberRole: async (projectId, userId, role) => {
    return apiRequest(`/api/v1/projects/${projectId}/members/${userId}?role=${role}`, {
      method: 'PATCH',
    });
  },

  removeMember: async (projectId, userId) => {
    return apiRequest(`/api/v1/projects/${projectId}/members/${userId}`, {
      method: 'DELETE',
    });
  },
};
