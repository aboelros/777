import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { motion } from 'framer-motion';
import { Activity, TrendingUp, Sparkles, ArrowRight } from 'lucide-react';
import { Link } from 'react-router-dom';
import GlassCard from '@/components/ui/GlassCard';
import UsageCard from '@/components/UsageCard';
import UsageAlertBanner from '@/features/analytics/components/UsageAlertBanner';
import UsageResourceTable from '@/features/analytics/components/UsageResourceTable';
import api from '@/services/api';

export default function UsageDashboard() {
  const { data: subscription, isLoading, error: subError } = useQuery({
    queryKey: ['my-subscription'],
    queryFn: async () => {
      const response = await api.subscriptions.getMySubscription();
      return response?.subscription || response;
    },
  });

  const { data: percentagesData, error: pctError } = useQuery({
    queryKey: ['usage-percentages'],
    queryFn: () => api.subscriptions.getUsagePercentage(),
    enabled: !!subscription
  });

  const percentages = percentagesData?.percentages || {};

  const { data: alerts } = useQuery({
    queryKey: ['usage-alerts'],
    queryFn: async () => {
      try {
        return await api.subscriptions.getUsageAlerts();
      } catch {
        return { should_alert: false, alerts: {} };
      }
    },
    enabled: !!subscription
  });

  const { data: overages } = useQuery({
    queryKey: ['overages'],
    queryFn: async () => {
      try {
        return await api.subscriptions.getOverages();
      } catch {
        return { overages: [], total_cost: 0 };
      }
    },
    enabled: !!subscription && subscription?.tier !== 'free'
  });

  return (
    <div className="min-h-screen p-6 max-w-7xl mx-auto space-y-8">
      {/* Header */}
      <div>
        <motion.div initial={{ opacity: 0, y: -10 }} animate={{ opacity: 1, y: 0 }} className="inline-flex items-center gap-2 px-3.5 py-1.5 bg-sky-500/10 border border-sky-500/20 rounded-full mb-3">
          <Activity className="w-4 h-4 text-sky-400" />
          <span className="text-sky-400 text-xs font-semibold uppercase tracking-wider">Workspace Telemetry</span>
        </motion.div>
        <h1 className="text-3xl font-bold text-[var(--color-text-primary)]">
          Usage & Quotas
        </h1>
        <p className="text-sm text-[var(--color-text-muted)] mt-1">
          Monitor real-time consumption across messaging, AI operations, and attached channels.
        </p>
      </div>

      {/* Error / Loading States */}
      {(subError || pctError) && (
        <div className="p-4 rounded-xl bg-red-500/10 border border-red-500/30 text-red-400 text-sm">
          Unable to load live usage and quota metrics. Please refresh or try again later.
        </div>
      )}

      {isLoading && !subscription ? (
        <div className="flex justify-center py-12">
          <div className="w-8 h-8 border-2 border-sky-500 border-t-transparent rounded-full animate-spin" />
        </div>
      ) : null}

      {/* Alert Banner */}
      <UsageAlertBanner alerts={alerts} overages={overages} />

      {/* Current Plan Overview */}
      {subscription && (
        <GlassCard className="p-6">
          <div className="flex flex-col sm:flex-row items-start sm:items-center justify-between gap-4">
            <div className="flex items-center gap-4">
              <div className="p-3 rounded-xl bg-gradient-to-br from-sky-500 to-blue-600 text-white shadow-md">
                <Sparkles className="w-6 h-6" />
              </div>
              <div>
                <p className="text-xs uppercase font-medium text-[var(--color-text-muted)] tracking-wider">Current Workspace Plan</p>
                <div className="flex items-center gap-2">
                  <p className="text-2xl font-bold text-[var(--color-text-primary)] capitalize">
                    {subscription.tier_info?.name || subscription.tier}
                  </p>
                  {subscription.billing_cycle === 'internal_owner_test' && (
                    <span className="px-2 py-0.5 text-[10px] font-semibold uppercase rounded-full bg-amber-500/20 text-amber-300 border border-amber-500/30">
                      Internal Test
                    </span>
                  )}
                </div>
              </div>
            </div>
            <Link
              to="/subscription"
              className="px-4 py-2 bg-sky-500 hover:bg-sky-600 text-white text-xs font-semibold rounded-lg flex items-center gap-1.5 transition-colors"
            >
              Manage Subscription <ArrowRight className="w-4 h-4" />
            </Link>
          </div>
        </GlassCard>
      )}

      {/* Usage Cards Grid */}
      <div>
        <h2 className="text-xl font-bold text-[var(--color-text-primary)] mb-4 flex items-center gap-2">
          <TrendingUp className="w-5 h-5 text-sky-400" />
          Resource Allocation
        </h2>
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
          {['messages', 'orders', 'ai_requests', 'projects'].map((resource) => (
            <UsageCard
              key={resource}
              resource={resource}
              used={subscription?.usage?.[resource] || 0}
              limit={subscription?.limits_status?.[resource]?.limit || 0}
              percentage={percentages?.[resource] || 0}
              alerts={alerts?.alerts}
            />
          ))}
        </div>
      </div>

      {/* Detailed Resource Table */}
      <UsageResourceTable
        limitsStatus={subscription?.limits_status}
        percentages={percentages}
      />
    </div>
  );
}
