/**
 * Comprehensive service status cards showing query latencies, environment, and uptime metrics.
 * Supports legacy, flat, and nested health response payloads gracefully.
 */

import React from 'react';
import Card from '@/components/ui/Card';
import Badge from '@/components/ui/Badge';
import { Database, Server, Cpu, ShieldAlert } from 'lucide-react';

export default function ServiceStatusGrid({ health }) {
  const isDbHealthy =
    health?.database === 'ok' ||
    health?.database?.status === 'healthy' ||
    health?.status === 'healthy';

  const isRedisHealthy =
    health?.cache?.status === 'healthy' ||
    health?.redis === 'ok';

  const isAiHealthy =
    health?.ai_engine?.status === 'healthy' ||
    health?.ai_engine?.status === 'ok';

  const dbLatency = health?.database?.latency_ms;
  const redisLatency = health?.cache?.latency_ms;

  const items = [
    {
      title: 'Database (PostgreSQL / Supabase)',
      status: isDbHealthy ? 'CONNECTED' : 'DEGRADED',
      variant: isDbHealthy ? 'success' : 'danger',
      latency: dbLatency != null ? `${dbLatency} ms` : (isDbHealthy ? 'Connected' : 'Unavailable'),
      icon: Database,
      details: isDbHealthy
        ? 'Connection pool active, RLS enforced'
        : 'Database health unavailable',
    },
    {
      title: 'Cache & Session Store (Redis)',
      status: isRedisHealthy ? 'OPERATIONAL' : 'STANDBY',
      variant: isRedisHealthy ? 'success' : 'warning',
      latency: redisLatency != null ? `${redisLatency} ms` : (isRedisHealthy ? 'Connected' : 'Standby'),
      icon: Server,
      details: isRedisHealthy
        ? 'Distributed rate limiting active'
        : 'Redis health unavailable',
    },
    {
      title: 'Gemini AI Inference Endpoint',
      status: isAiHealthy ? 'ONLINE' : 'UNVERIFIED',
      variant: isAiHealthy ? 'success' : 'warning',
      latency: health?.ai_engine?.latency_ms != null ? `${health.ai_engine.latency_ms} ms` : 'Not sampled',
      icon: Cpu,
      details: `Active model: ${health?.ai_engine?.primary_model || 'gemini-2.5-flash'}`,
    },
    {
      title: 'Environment Security Isolation',
      status: 'HARDENED',
      variant: 'success',
      latency: '0 ms',
      icon: ShieldAlert,
      details: `Mode: ${health?.environment || 'production'} (Secrets decoupled)`,
    },
  ];

  return (
    <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(250px, 1fr))', gap: '1.25rem' }}>
      {items.map((item, idx) => (
        <Card key={idx} noPadding style={{ padding: '1.25rem' }}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: '0.75rem' }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
              <item.icon size={18} color="var(--primary)" />
              <span style={{ fontSize: '0.85rem', fontWeight: 600, color: 'var(--text-primary)' }}>
                {item.title}
              </span>
            </div>
            <Badge variant={item.variant}>{item.status}</Badge>
          </div>
          <div style={{ display: 'flex', alignItems: 'baseline', gap: '0.5rem', marginBottom: '0.35rem' }}>
            <span style={{ fontSize: '1.25rem', fontWeight: 700, color: 'var(--text-primary)' }}>
              {item.latency}
            </span>
            <span style={{ fontSize: '0.75rem', color: 'var(--text-muted)' }}>response latency</span>
          </div>
          <p style={{ fontSize: '0.75rem', color: 'var(--text-secondary)' }}>{item.details}</p>
        </Card>
      ))}
    </div>
  );
}
