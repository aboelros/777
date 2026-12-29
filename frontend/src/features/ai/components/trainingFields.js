export const channels = {
  whatsapp: 'WhatsApp', instagram: 'Instagram', facebook: 'Facebook',
  telegram: 'Telegram', tiktok: 'TikTok',
};

export const topicLabels = (ar) => ({
  greeting: ar ? 'الترحيب' : 'Greeting', pricing: ar ? 'الأسعار' : 'Pricing',
  shipping: ar ? 'الشحن' : 'Delivery', returns: ar ? 'الاسترجاع والاستبدال' : 'Returns & exchanges',
  sizing: ar ? 'المقاسات' : 'Sizing', stock: ar ? 'المخزون' : 'Availability',
  payment: ar ? 'الدفع' : 'Payment', orders: ar ? 'الطلبات' : 'Orders',
  discount: ar ? 'الخصومات' : 'Discounts', complaint: ar ? 'الشكاوى' : 'Complaints',
});

export const inputStyle = 'w-full rounded-xl bg-surface-main border border-white/10 px-3 py-2.5 text-sm text-primary placeholder:text-muted focus:outline-none focus:border-brand-accent focus:ring-1 focus:ring-brand-accent';

export function toPair(raw) {
  if (typeof raw === 'string') return { customer: '', reply: raw, legacy: true };
  return { customer: raw?.customer ?? raw?.question ?? raw?.input ?? '', reply: raw?.reply ?? raw?.answer ?? raw?.output ?? '' };
}

export function editableRule(rule = {}) {
  return {
    title: rule.title ?? '', instruction: rule.instruction ?? '', priority: rule.priority ?? 5,
    is_active: rule.is_active ?? true, category: rule.category || 'service',
    active_for_platforms: (rule.active_for_platforms || []).filter(v => v !== 'all'),
    active_for_topics: (rule.active_for_topics || []).filter(v => v !== 'all'),
    examples: (rule.examples || []).map(toPair),
  };
}

export function savePayload(form) {
  return {
    ...form, title: form.title.trim(), instruction: form.instruction.trim(),
    examples: form.examples.map(({ customer, reply, legacy }) =>
      legacy && !customer.trim() ? reply : { customer: customer.trim(), reply: reply.trim() }),
  };
}

export function ruleMatches(rule, search) {
  const text = [rule.title, rule.instruction, ...(rule.examples || []).flatMap(raw => {
    const { customer, reply } = toPair(raw);
    return [customer, reply];
  })].join(' ');
  return text.toLowerCase().includes(search.trim().toLowerCase());
}
