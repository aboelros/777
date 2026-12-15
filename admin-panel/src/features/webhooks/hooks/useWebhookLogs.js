/**
 * Hook for polling webhook event deliveries and dispatching retry requests.
 * Resilient to endpoint availability during deployments.
 */

import { useState, useEffect } from 'react';
import { adminApi } from '@/lib/api';

export function useWebhookLogs(page = 1, statusFilter = '') {
  const [data, setData] = useState({ total: 0, items: [] });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  const fetchLogs = async () => {
    try {
      setLoading(true);
      setError(null);
      const res = await adminApi.getWebhookLogs(page, statusFilter);
      setData(res.data);
    } catch (err) {
      setData({ total: 0, items: [] });
      setError(err?.response?.data?.detail || err?.message || 'Failed to fetch webhook records');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchLogs();
  }, [page, statusFilter]);

  const retryWebhook = async (deliveryId) => {
    try {
      await adminApi.retryWebhook(deliveryId);
      await fetchLogs();
    } catch (err) {
      setError(err?.response?.data?.detail || err?.message || 'Failed to retry webhook delivery');
      throw err;
    }
  };

  return {
    logs: data.items,
    total: data.total,
    loading,
    error,
    refetch: fetchLogs,
    retryWebhook,
  };
}
