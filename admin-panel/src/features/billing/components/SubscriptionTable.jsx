/**
 * Subscription table displaying merchant tiers, limits, and manual override actions.
 * Fully responsive with mobile horizontal touch scrolling.
 */

import Badge from '@/components/ui/Badge';
import Button from '@/components/ui/Button';
import { Sliders } from 'lucide-react';

export default function SubscriptionTable({ subscriptions = [], loading = false, onOverride }) {
  if (loading) {
    return (
      <div style={{ display: 'flex', justifyContent: 'center', padding: '3rem' }}>
        <div className="spinner" style={{ width: '32px', height: '32px' }} />
      </div>
    );
  }

  if (subscriptions.length === 0) {
    return (
      <div style={{ textAlign: 'center', padding: '3rem', color: 'var(--text-muted)' }}>
        No subscription records found.
      </div>
    );
  }

  const getTierVariant = (tier) => {
    switch (tier?.toLowerCase()) {
      case 'enterprise':
      case 'scale':
        return 'primary';
      case 'growth':
      case 'professional':
        return 'success';
      case 'starter':
        return 'warning';
      default:
        return 'outline';
    }
  };

  return (
    <div className="table-responsive-container">
      <table style={{ width: '100%', minWidth: '680px', borderCollapse: 'collapse', textAlign: 'left' }}>
        <thead>
          <tr style={{ borderBottom: '1px solid var(--border)', background: 'rgba(255, 255, 255, 0.02)' }}>
            <th style={{ padding: '0.85rem 1.25rem', fontSize: '0.75rem', color: 'var(--text-muted)', textTransform: 'uppercase' }}>Merchant</th>
            <th style={{ padding: '0.85rem 1.25rem', fontSize: '0.75rem', color: 'var(--text-muted)', textTransform: 'uppercase' }}>Current Plan</th>
            <th style={{ padding: '0.85rem 1.25rem', fontSize: '0.75rem', color: 'var(--text-muted)', textTransform: 'uppercase' }}>Status</th>
            <th style={{ padding: '0.85rem 1.25rem', fontSize: '0.75rem', color: 'var(--text-muted)', textTransform: 'uppercase' }}>Monthly Limits</th>
            <th style={{ padding: '0.85rem 1.25rem', fontSize: '0.75rem', color: 'var(--text-muted)', textTransform: 'uppercase' }}>Revenue</th>
            <th style={{ padding: '0.85rem 1.25rem', fontSize: '0.75rem', color: 'var(--text-muted)', textTransform: 'uppercase', textAlign: 'right' }}>Actions</th>
          </tr>
        </thead>
        <tbody>
          {subscriptions.map((s) => {
            const tier = s.tier || s.plan_type || 'FREE';
            const statusStr = String(s.status || (s.is_active ? 'active' : 'cancelled')).toLowerCase();
            const isActive = statusStr === 'active' || statusStr === 'trial';
            const isInternalTest = s.billing_cycle === 'internal_owner_test' || s.is_internal_test === true;
            const orderLimit = s.limit_orders ?? s.order_limit;
            const msgLimit = s.limit_messages ?? s.message_limit;
            const storageLimit = s.limit_storage_gb ?? s.storage_limit_gb;
            const revenue = s.total_paid ?? 0;
            return (
            <tr key={s.id} style={{ borderBottom: '1px solid var(--border)' }}>
              <td style={{ padding: '0.9rem 1.25rem' }}>
                <div style={{ fontWeight: 600, color: 'var(--text-primary)', fontSize: '0.875rem' }}>
                  {s.user_name || 'Merchant'}
                </div>
                <div style={{ fontSize: '0.75rem', color: 'var(--text-muted)' }}>
                  {s.user_email}
                </div>
              </td>
              <td style={{ padding: '0.9rem 1.25rem' }}>
                <div style={{ display: 'flex', gap: '0.35rem', flexWrap: 'wrap' }}>
                  <Badge variant={getTierVariant(tier)}>
                    {String(tier).toUpperCase()}
                  </Badge>
                  {isInternalTest && (
                    <Badge variant="warning">INTERNAL TEST</Badge>
                  )}
                </div>
              </td>
              <td style={{ padding: '0.9rem 1.25rem' }}>
                <Badge variant={isActive ? 'success' : 'danger'}>
                  {statusStr.toUpperCase()}
                </Badge>
              </td>
              <td style={{ padding: '0.9rem 1.25rem', fontSize: '0.78rem', color: 'var(--text-secondary)' }}>
                {orderLimit ? `${Number(orderLimit).toLocaleString()} orders` : 'Orders: n/a'}
                {msgLimit ? ` · ${Number(msgLimit).toLocaleString()} msgs` : ''}
                {s.limit_team_members != null && ` · ${s.limit_team_members >= 999999 ? 'Unlimited' : s.limit_team_members} team seats`}
                {storageLimit ? ` · ${Number(storageLimit)} GB` : ''}
              </td>
              <td style={{ padding: '0.9rem 1.25rem', fontSize: '0.85rem', fontWeight: 600, color: 'var(--text-primary)' }}>
                {s.currency || 'USD'} {Number(revenue).toFixed(2)}
              </td>
              <td style={{ padding: '0.9rem 1.25rem', textAlign: 'right' }}>
                <Button variant="secondary" size="sm" onClick={() => onOverride?.(s)}>
                  <Sliders size={14} style={{ marginRight: '0.35rem' }} />
                  Override
                </Button>
              </td>
            </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
