/**
 * Hook for managing SaaS subscriptions, billing tiers, and quota limits.
 * Resilient to endpoint availability during deployments.
 */

import { useState, useEffect } from 'react';
import { adminApi } from '@/lib/api';

export function useSubscriptions(page = 1) {
  const [data, setData] = useState({ total: 0, items: [] });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  const fetchSubscriptions = async () => {
    try {
      setLoading(true);
      setError(null);
      const res = await adminApi.getSubscriptions(page);
      setData(res.data);
    } catch (err) {
      setData({ total: 0, items: [] });
      setError(err?.response?.data?.detail || err?.message || 'Failed to fetch subscription records');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchSubscriptions();
  }, [page]);

  const overrideLimits = async (userId, payload) => {
    try {
      await adminApi.overrideSubscription(userId, payload);
      await fetchSubscriptions();
    } catch (err) {
      setError(err?.response?.data?.detail || err?.message || 'Failed to update subscription override');
      throw err;
    }
  };

  return {
    subscriptions: data.items,
    total: data.total,
    loading,
    error,
    refetch: fetchSubscriptions,
    overrideLimits,
  };
}
