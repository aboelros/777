import PropTypes from 'prop-types';
import { Check, X } from 'lucide-react';
import GlassCard from '@/components/ui/GlassCard';

/**
 * FeatureComparisonTable - Complete tabular breakdown of tier limits and features
 */
export default function FeatureComparisonTable({ plans, t }) {
  const labels = t('subscription.comparison.features');
  const numericFeatures = [
    { label: labels.projects, key: 'projects' },
    { label: labels.messages, key: 'messages' },
    { label: labels.orders, key: 'orders' },
    { label: labels.ai_requests, key: 'ai_requests' },
    { label: labels.integrations, key: 'integrations' },
    { label: labels.storage, key: 'storage_gb' },
    { label: labels.team_members, key: 'team_members' }
  ];

  const booleanFeatures = [
    { label: labels.ai_automation, key: 'ai_automation' },
    { label: labels.advanced_reports, key: 'advanced_reports' },
    { label: labels.social_media, key: 'social_media_management' },
    { label: labels.memory, key: 'conversation_memory' },
    { label: labels.order_auto, key: 'order_automation' },
    { label: labels.api, key: 'api_access' },
    { label: labels.white_label, key: 'white_label' },
    { label: labels.custom_ai, key: 'custom_ai' }
  ];

  return (
    <div className="mt-12">
      <h2 className="text-2xl font-bold text-[var(--color-text-primary)] text-center mb-6">
        {t('subscription.comparison.title')}
      </h2>
      <GlassCard className="p-4">
        <div className="overflow-x-auto">
          <table className="w-full text-start text-sm border-collapse">
            <thead>
              <tr className="border-b border-[var(--color-border)]">
                <th className="py-3 px-4 font-semibold text-[var(--color-text-primary)]">{t('subscription.comparison.header_feature')}</th>
                {plans.map((plan) => (
                  <th key={plan.tier} className="text-center py-3 px-4 font-semibold text-[var(--color-text-primary)] capitalize">
                    {plan.name}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--color-border)]">
              {numericFeatures.map((f) => (
                <tr key={f.key} className="hover:bg-[var(--color-surface-hover)]">
                  <td className="py-3 px-4 text-[var(--color-text-secondary)]">{f.label}</td>
                  {plans.map((plan) => {
                    const val = plan.limits?.[f.key];
                    const isUnlimited = val >= 999999;
                    return (
                      <td key={plan.tier} className="text-center py-3 px-4 font-medium text-[var(--color-text-primary)] font-numeric">
                        {isUnlimited ? (
                          <span className="text-sky-400 font-semibold">{t('subscription.comparison.unlimited')}</span>
                        ) : f.key === 'storage_gb' ? (
                          `${val} GB`
                        ) : (
                          val?.toLocaleString() ?? '-'
                        )}
                      </td>
                    );
                  })}
                </tr>
              ))}
              {booleanFeatures.map((f) => (
                <tr key={f.key} className="hover:bg-[var(--color-surface-hover)]">
                  <td className="py-3 px-4 text-[var(--color-text-secondary)]">{f.label}</td>
                  {plans.map((plan) => (
                    <td key={plan.tier} className="text-center py-3 px-4">
                      {plan.limits?.[f.key] ? (
                        <Check className="w-4 h-4 text-emerald-400 mx-auto" />
                      ) : (
                        <X className="w-4 h-4 text-slate-500 mx-auto" />
                      )}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </GlassCard>
    </div>
  );
}

FeatureComparisonTable.propTypes = {
  plans: PropTypes.array.isRequired,
  t: PropTypes.func.isRequired
};
