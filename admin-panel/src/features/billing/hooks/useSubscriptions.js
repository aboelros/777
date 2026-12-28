/**
 * Hook for managing SaaS subscriptions, billing tiers, and quota limits.
 * Resilient to endpoint availability during deployments.
 */

import { useState, useEffect } from 'react';
import { adminApi } from '@/lib/api';

export function useSubscriptions(page = 1) {
  const [result, setResult] = useState(null);
  const [revision, refresh] = useState(0);
  const loading = result?.page !== page || result?.revision !== revision;
  const data = loading ? { items: [], total: 0 } : result.data;
  const error = loading ? null : result.error;
  const refetch = () => refresh(n => n + 1);

  useEffect(() => {
    let live = true;
    adminApi.getSubscriptions(page).then(({ data }) => {
      if (live) setResult({ page, revision, data, error: null });
    }).catch(err => {
      if (live) setResult({
        page, revision, data: { items: [], total: 0 },
        error: err?.response?.data?.detail || err.message || 'Failed to load subscriptions',
      });
    });
    return () => { live = false; };
  }, [page, revision]);

  const overrideLimits = async (userId, payload) => {
    await adminApi.overrideSubscription(userId, payload);
    refetch();
  };

  return {
    subscriptions: data.items,
    total: data.total,
    pageSize: data.page_size ?? 20,
    paidUsd: data.paid_usd,
    activePaid: data.active_paid_tiers,
    freeTiers: data.free_tiers,
    loading,
    error,
    refetch,
    overrideLimits,
  };
}
