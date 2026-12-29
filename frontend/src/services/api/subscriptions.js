import { apiRequest } from './core';

export const subscriptions = {
  getPlans: async () => {
    return apiRequest('/api/v1/subscriptions/plans');
  },

  getMySubscription: async () => {
    return apiRequest('/api/v1/subscriptions/my-subscription');
  },

  getUsagePercentage: async () => {
    return apiRequest('/api/v1/subscriptions/usage-percentage');
  },

  getUsageAlerts: async () => {
    return apiRequest('/api/v1/subscriptions/usage-alerts');
  },

  getOverages: async () => {
    return apiRequest('/api/v1/subscriptions/overages');
  },

  latestChange: () => apiRequest('/api/v1/subscriptions/change-requests/latest'),
  requestChange: data => apiRequest('/api/v1/subscriptions/change-requests', {
    method: 'POST', body: JSON.stringify(data),
  }),
  withdraw: id => apiRequest(`/api/v1/subscriptions/change-requests/${id}/cancel`, { method: 'POST' }),
};
