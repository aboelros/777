/**
 * Hook to fetch overview metrics and system diagnostics.
 * Resilient to endpoint availability during deployments.
 */

import { useState, useEffect } from 'react';
import { adminApi } from '@/lib/api';

export function useDashboardMetrics(days = 30) {
  const [metrics, setMetrics] = useState(null);
  const [health, setHealth] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  const fetchData = async () => {
    try {
      setLoading(true);
      setError(null);

      // Fetch health
      try {
        const healthRes = await adminApi.getHealth();
        setHealth(healthRes.data);
      } catch (hErr) {
        setHealth(null);
        setError(hErr?.response?.data?.detail || hErr?.message || 'Health endpoint unavailable');
      }

      // Fetch dashboard metrics
      try {
        const metricsRes = await adminApi.getDashboard(days);
        setMetrics(metricsRes.data);
      } catch (mErr) {
        setMetrics(null);
        setError(mErr?.response?.data?.detail || mErr?.message || 'Dashboard metrics unavailable');
      }
    } catch (err) {
      console.error('Failed to load telemetry:', err);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchData();
  }, [days]);

  return { metrics, health, loading, error, refetch: fetchData };
}
