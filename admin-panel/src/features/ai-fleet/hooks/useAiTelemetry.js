/**
 * Hook for polling AI fleet telemetry and model performance data.
 * Resilient to endpoint availability during deployments.
 */

import { useState, useEffect } from 'react';
import { adminApi } from '@/lib/api';

export function useAiTelemetry() {
  const [telemetry, setTelemetry] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  const fetchTelemetry = async () => {
    try {
      setLoading(true);
      setError(null);
      const res = await adminApi.getAiTelemetry();
      setTelemetry(res.data);
    } catch (err) {
      setTelemetry(null);
      setError(err?.response?.data?.detail || err?.message || 'Failed to fetch AI telemetry');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchTelemetry();
  }, []);

  return { telemetry, loading, error, refetch: fetchTelemetry };
}
