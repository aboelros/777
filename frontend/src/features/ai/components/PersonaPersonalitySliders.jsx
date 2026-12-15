import React from 'react';
import { Sliders } from 'lucide-react';

export default function PersonaPersonalitySliders({ form, setForm }) {
  const sliders = [
    {
      key: 'formality',
      label: 'مستوى الرسمية (Formality)',
      val: form.formality_level,
      set: (v) => setForm({ ...form, formality_level: v }),
      low: 'عفوي وودي جداً',
      high: 'رسمي ومتحفظ'
    },
    {
      key: 'friendliness',
      label: 'الدفء والود (Friendliness)',
      val: form.personality_traits.friendliness,
      set: (v) => setForm({ ...form, personality_traits: { ...form.personality_traits, friendliness: v } }),
      low: 'موجز وعملي',
      high: 'مرحب وممتن جداً'
    },
    {
      key: 'enthusiasm',
      label: 'الحماس والطاقة (Enthusiasm)',
      val: form.personality_traits.enthusiasm,
      set: (v) => setForm({ ...form, personality_traits: { ...form.personality_traits, enthusiasm: v } }),
      low: 'هادئ ورصين',
      high: 'حيوي ومتحمس'
    },
    {
      key: 'conciseness',
      label: 'الإيجاز (Conciseness)',
      val: form.personality_traits.conciseness,
      set: (v) => setForm({ ...form, personality_traits: { ...form.personality_traits, conciseness: v } }),
      low: 'شرح مستفيض',
      high: 'نقاط مقتضبة'
    },
    {
      key: 'humor',
      label: 'الفكاهة والمرح (Humor)',
      val: form.personality_traits.humor,
      set: (v) => setForm({ ...form, personality_traits: { ...form.personality_traits, humor: v } }),
      low: 'جاد تماماً',
      high: 'طريف ومرح'
    },
    {
      key: 'premium',
      label: 'الفخامة والرقي (Premium Tone)',
      val: form.personality_traits.premium,
      set: (v) => setForm({ ...form, personality_traits: { ...form.personality_traits, premium: v } }),
      low: 'شعبي وفي المتناول',
      high: 'فاخر وانتقائي'
    },
  ];

  return (
    <div className="glass-card p-5 rounded-2xl border border-white/10 space-y-4">
      <h3 className="text-sm font-bold text-white flex items-center gap-2">
        <Sliders className="w-4 h-4 text-accent-primary" />
        سمات الشخصية المحدودة (Bounded Dimensions 1–5)
      </h3>
      <div className="grid grid-cols-1 sm:grid-cols-3 gap-6">
        {sliders.map((slider) => (
          <div key={slider.key} className="space-y-1.5 p-3 rounded-xl bg-white/5 border border-white/5">
            <div className="flex justify-between items-center text-xs">
              <span className="font-semibold text-slate-200">{slider.label}</span>
              <span className="text-accent-primary font-bold">{slider.val}/5</span>
            </div>
            <input
              type="range"
              min="1"
              max="5"
              value={slider.val}
              onChange={(e) => slider.set(parseInt(e.target.value, 10))}
              className="w-full accent-accent-primary cursor-pointer"
            />
            <div className="flex justify-between text-[10px] text-slate-400">
              <span>{slider.low}</span>
              <span>{slider.high}</span>
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}
