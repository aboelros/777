import React from 'react';
import { Target } from 'lucide-react';

const OBJECTIVES = [
  { key: 'lead_qualification', label: 'تأهيل العميل المحتمل' },
  { key: 'product_discovery', label: 'استكشاف وتوجيه المنتجات' },
  { key: 'conversion', label: 'إتمام البيع المباشر' },
  { key: 'upselling', label: 'اقتراح منتجات أعلى قيمة' },
  { key: 'cross_selling', label: 'اقتراح منتجات مكملة' },
  { key: 'cart_recovery', label: 'استرجاع السلات المتروكة' },
  { key: 'customer_support', label: 'دعم العملاء وحل المشاكل' },
  { key: 'retention', label: 'بناء ولاء العملاء الدائم' },
];

export default function PersonaSalesObjectives({ form, setForm }) {
  const toggleObjective = (key, checked) => {
    setForm({
      ...form,
      sales_objectives: { ...form.sales_objectives, [key]: checked }
    });
  };

  return (
    <div className="glass-card p-5 rounded-2xl border border-white/10 space-y-4">
      <h3 className="text-sm font-bold text-white flex items-center gap-2">
        <Target className="w-4 h-4 text-emerald-400" />
        الأهداف الاستراتيجية للبيع والمحادثة (Sales Strategy Objectives)
      </h3>
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
        {OBJECTIVES.map((obj) => (
          <label
            key={obj.key}
            className={`p-3 rounded-xl border cursor-pointer text-xs flex items-center justify-between transition ${
              form.sales_objectives[obj.key]
                ? 'bg-emerald-500/10 border-emerald-500/30 text-emerald-300 font-bold'
                : 'bg-white/5 border-white/10 text-slate-400'
            }`}
          >
            <span>{obj.label}</span>
            <input
              type="checkbox"
              checked={!!form.sales_objectives[obj.key]}
              onChange={(e) => toggleObjective(obj.key, e.target.checked)}
              className="rounded accent-emerald-500"
            />
          </label>
        ))}
      </div>
    </div>
  );
}
