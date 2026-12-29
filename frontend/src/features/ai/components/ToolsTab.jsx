import { PackageSearch, ShoppingBag, Truck, ClipboardList } from 'lucide-react';
import { useTranslation } from '@/lib/translations';

export default function ToolsTab() {
  const ar = useTranslation().language === 'ar';
  const tools = [
    [PackageSearch, 'check_inventory', ar ? 'الأسعار والتوفر' : 'Prices and availability',
      ar ? 'يراجع سعر المنتج والمقاس واللون والمخزون الحالي بعد خصم المحجوز.' : 'Check current prices, variants and stock after reservations.'],
    [ShoppingBag, 'create_order', ar ? 'تسجيل الطلب' : 'Order creation',
      ar ? 'يحتاج ملخصًا مطابقًا للمنتج والكمية والسعر، ثم تأكيدًا صريحًا من العميل.' : 'Requires a matching item, quantity and price summary followed by explicit confirmation.'],
    [Truck, 'track_order', ar ? 'تتبع الطلب' : 'Order tracking',
      ar ? 'يراجع حالة طلب العميل برقم الطلب أو آخر طلب له.' : 'Check a customer’s order by reference or look up their latest order.'],
    [ClipboardList, 'fetch_order_details', ar ? 'تفاصيل الطلب' : 'Order details',
      ar ? 'يراجع تفاصيل طلب يخص العميل في المتجر الحالي.' : 'Look up details for an order belonging to this customer and store.'],
  ];
  return (
    <section className="space-y-4">
      <p className="text-secondary text-sm">{ar
        ? 'الأدوات دي بتعتمد على دعم مزوّد الذكاء الاصطناعي لاستدعاء الأدوات في الرسائل الخاصة. اختبار التدريب مش بينفّذ طلبات.'
        : 'These actions require a provider with tool support in private messages. Training tests never place orders.'}</p>
      <div className="grid gap-4 sm:grid-cols-2">
        {tools.map(([Icon, id, title, description]) => (
          <article key={id} className="rounded-2xl border border-white/10 bg-surface-card p-5 space-y-3">
            <h3 className="font-bold flex items-center gap-2"><Icon size={18} className="text-brand-accent" />{title}</h3>
            <p className="text-sm leading-6 text-secondary">{description}</p>
            <code dir="ltr" className="text-xs text-muted">{id}</code>
          </article>
        ))}
      </div>
    </section>
  );
}
