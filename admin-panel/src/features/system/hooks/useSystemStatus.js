/**
 * Hook for polling system diagnostics, latency, and audit logs.
 * Resilient to endpoint availability during deployments.
 */

import { useState, useEffect } from 'react';
import { adminApi } from '@/lib/api';

export function useSystemStatus(auditPage = 1) {
  const [health, setHealth] = useState(null);
  const [auditLogs, setAuditLogs] = useState({ total: 0, items: [] });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  const fetchStatus = async () => {
    try {
      setLoading(true);
      setError(null);

      // Fetch health
      try {
        const hRes = await adminApi.getHealth();
        setHealth(hRes.data);
      } catch (hErr) {
        setHealth(null);
        setError(hErr?.response?.data?.detail || hErr?.message || 'Health check unavailable');
      }

      // Fetch audit logs
      try {
        const aRes = await adminApi.getAuditLogs(auditPage);
        setAuditLogs(aRes.data || { total: 0, items: [] });
      } catch (aErr) {
        setAuditLogs({ total: 0, items: [] });
        setError(aErr?.response?.data?.detail || aErr?.message || 'Audit logs unavailable');
      }
    } catch (err) {
      console.error('Failed to poll system status:', err);
      if (err.response?.status !== 404) {
        setError(err.response?.data?.detail || 'Telemetry syncing');
      }
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchStatus();
  }, [auditPage]);

  return { health, auditLogs: auditLogs.items || [], auditTotal: auditLogs.total || 0, loading, error, refetch: fetchStatus };
}
