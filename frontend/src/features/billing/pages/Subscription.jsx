import { useState } from 'react';
import { Link } from 'react-router-dom';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { Crown, Zap, Users, TrendingUp, Star, Layers, Rocket } from 'lucide-react';
import { toast } from 'sonner';
import api from '@/services/api';
import { useTranslation } from '@/lib/translations';
import { useAuthStore } from '@/store/authStore';
import CurrentSubscriptionBanner from '@/features/billing/components/CurrentSubscriptionBanner';
import PricingPlanCard from '@/features/billing/components/PricingPlanCard';
import FeatureComparisonTable from '@/features/billing/components/FeatureComparisonTable';
import Button from '@/components/ui/Button';

const billing = api.subscriptions;
const getTierIcon = tier => ({ starter: Zap, growth: Layers, professional: Users, scale: Rocket, business: TrendingUp, enterprise: Crown }[tier] || Star);
const getTierColor = tier => ({
  starter: 'from-blue-500 to-sky-600', growth: 'from-teal-500 to-cyan-600',
  professional: 'from-sky-500 to-blue-600', scale: 'from-indigo-500 to-violet-600',
  business: 'from-amber-500 to-orange-600', enterprise: 'from-amber-400 to-yellow-600'
}[tier] || 'from-slate-500 to-slate-700');

export default function Subscription() {
  const [cycle, setCycle] = useState('monthly');
  const client = useQueryClient();
  const { t, language } = useTranslation();
  const uid = useAuthStore(s => s.user?.id);
  const ar = language === 'ar';
  const tr = (arabic, english) => ar ? arabic : english;
  const key = ['account-billing', uid];
  const catalog = useQuery({ queryKey: ['subscription-plans'], queryFn: billing.getPlans });
  const account = useQuery({
    queryKey: [...key, 'current'], queryFn: billing.getMySubscription, staleTime: 0, refetchInterval: 30000,
  });
  const history = useQuery({
    queryKey: [...key, 'latest'], queryFn: billing.latestChange, staleTime: 0, refetchInterval: 30000,
  });
  const plans = catalog.data?.plans || [];
  const current = account.data?.subscription;
  const latest = history.data?.request;
  const pending = latest?.status === 'pending';
  const refresh = () => client.invalidateQueries({ queryKey: key });
  const mutation = useMutation({
    mutationFn: action => action.cancel ? billing.withdraw(action.cancel) : billing.requestChange(action),
    onSuccess: (_, action) => toast.success(action.cancel ? tr('تم سحب الطلب', 'Request withdrawn') :
      tr('تم تسجيل الطلب للمراجعة', 'Request submitted for review')),
    onError: () => toast.error(tr('تعذر تنفيذ الطلب. راجع آخر حالة.', 'Request failed. Check its latest status.')),
    onSettled: refresh,
  });
  const price = plan => cycle === 'monthly' ? plan.monthly_price : plan.annual_price;
  const savings = plan => {
    const total = 12 * plan.monthly_price;
    const amount = total - plan.annual_price;
    return cycle === 'annually' && amount > 0 ? { amount, percentage: Math.round(100 * amount / total) } : null;
  };
  const request = tier => {
    const plan = plans.find(p => p.tier === tier);
    const term = tier === 'free' ? 'monthly' : cycle;
    const summary = plan.name + ' · $' + price(plan) + ' · ' + t('subscription.billing.' + term);
    if (window.confirm(summary + '\n' + tr('إرسال طلب للمراجعة؟ لن يتم خصم مبلغ الآن.', 'Submit for review? No charge will be made now.')))
      mutation.mutate({ tier, billing_cycle: term });
  };
  const error = catalog.isError || account.isError || history.isError;
  const ready = !error && current && history.data && plans.length > 0;
  const labels = {
    pending: tr('قيد المراجعة', 'Pending review'), declined: tr('مرفوض', 'Declined'),
    completed: tr('تم التفعيل', 'Activated'), cancelled: tr('تم سحبه', 'Withdrawn'),
  };
  return (
    <div className="mx-auto w-full max-w-7xl space-y-7 p-4 sm:p-7" dir={ar ? 'rtl' : 'ltr'}>
      <header className="flex flex-wrap items-center justify-between gap-4">
        <h1 className="text-3xl font-bold text-[var(--color-text-primary)]">{t('subscription.title')}</h1>
        <Link className="flex items-center gap-2 text-sm font-semibold text-sky-400" to="/team"><Users size={17}/>{tr('إدارة الفريق', 'Manage team')}</Link>
      </header>
      {(error || (!catalog.isLoading && !plans.length)) && <div role="alert" className="flex flex-wrap items-center gap-3 text-rose-300">
        {tr('تعذر تحميل بيانات الاشتراك.', 'Could not load billing data.')}
        <Button variant="outline" onClick={() => { refresh(); catalog.refetch(); }}>{tr('إعادة المحاولة', 'Retry')}</Button>
      </div>}
      {(account.isLoading || catalog.isLoading || history.isLoading) && <p role="status">{t('subscription.states.loading')}</p>}
      {!account.isError && <CurrentSubscriptionBanner subscription={current} getTierColor={getTierColor} t={t} />}
      <div className="flex flex-wrap items-center justify-between gap-4 rounded-2xl border border-sky-400/20 bg-sky-500/5 p-5">
        <div className="space-y-2 text-sm text-[var(--color-text-secondary)]">
          <p>{tr('الطلب يخص حسابك. الإدارة بتراجعه قبل التفعيل. مفيش خصم أو تجديد تلقائي.', 'Requests apply to your account and require admin review. No automatic charges or renewal.')}</p>
          {latest && <p role="status" className="font-semibold text-sky-400">
            {tr('آخر طلب', 'Latest request')} · <bdi>{latest.tier} · USD {Number(latest.price_usd)}</bdi> · {t('subscription.billing.' + latest.billing_cycle)} · {labels[latest.status]}
          </p>}
          {current?.subscription?.expires_at && <p>{tr('نهاية الفترة', 'Term ends')} · {new Date(current.subscription.expires_at).toLocaleDateString(language)}</p>}
        </div>
        {pending && <Button variant="outline" disabled={mutation.isPending} onClick={() => mutation.mutate({cancel:latest.id})}>
          {tr('سحب الطلب', 'Withdraw request')}
        </Button>}
      </div>
      <div className="flex justify-center gap-2">
        {['monthly','annually'].map(term => <Button key={term} aria-pressed={cycle === term}
          variant={cycle === term ? 'primary' : 'secondary'} onClick={() => setCycle(term)}>
          {t('subscription.billing.' + term)}
        </Button>)}
      </div>
      <div className="grid grid-cols-1 gap-6 md:grid-cols-2 xl:grid-cols-3">
        {plans.map((plan, index) => <PricingPlanCard
          key={plan.tier} plan={plan} index={index} billingCycle={cycle}
          isCurrent={current?.tier === plan.tier && (plan.tier === 'free' || current.subscription?.billing_cycle === cycle)}
          isPopular={plan.tier === 'professional'} onUpgrade={request}
          isLoading={!ready || pending || mutation.isPending} getTierIcon={getTierIcon}
          getTierColor={getTierColor} getSavings={savings} getPrice={price} t={t}
        />)}
      </div>
      {plans.length > 0 && <FeatureComparisonTable plans={plans} t={t} />}
    </div>
  );
}
