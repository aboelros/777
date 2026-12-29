import { useEffect, useRef, useState } from 'react';
import { Plus, X, Trash2 } from 'lucide-react';
import { useTranslation } from '@/lib/translations';
import Button from '@/components/ui/Button';
import { channels, editableRule, inputStyle, savePayload, topicLabels } from './trainingFields';

function Scope({ label, choices, selected, onChange, ar }) {
  return (
    <fieldset>
      <legend className="mb-2 text-sm font-semibold">{label}</legend>
      <div className="flex flex-wrap gap-1.5">
        {[['all', ar ? 'الكل' : 'All'], ...Object.entries(choices)].map(([key, title]) => {
          const active = key === 'all' ? !selected.length : selected.includes(key);
          return <button type="button" key={key} aria-pressed={active}
            className={`rounded-full px-3 py-1.5 text-xs border ${active ? 'border-brand-accent/60 bg-brand-accent/10 text-brand-accent' : 'border-white/10 text-secondary hover:bg-surface-hover'}`}
            onClick={() => onChange(key === 'all' ? [] : active ? selected.filter(x => x !== key) : [...selected, key])}>
            {title}
          </button>;
        })}
      </div>
    </fieldset>
  );
}

export default function InstructionModal({ instruction, onClose, onSave, saving }) {
  const { language } = useTranslation();
  const ar = language === 'ar';
  const [form, setForm] = useState(() => editableRule(instruction || {}));
  const [error, setError] = useState('');
  const dialog = useRef(null);
  const tail = useRef(null);
  useEffect(() => {
    const node = dialog.current;
    node.showModal();
    return () => node.close();
  }, []);
  const field = (key, value) => setForm(prev => ({ ...prev, [key]: value }));
  const updatePair = (index, key, value) => field('examples',
    form.examples.map((pair, i) => i === index ? { ...pair, [key]: value } : pair));
  const add = () => {
    field('examples', [...form.examples, { customer: '', reply: '' }]);
    requestAnimationFrame(() => tail.current?.querySelector('input')?.focus());
  };
  const submit = async (event) => {
    event.preventDefault();
    const payload = savePayload(form);
    if (!payload.title || !payload.instruction || payload.examples.some(p => typeof p !== 'string' && (!p.customer || !p.reply))) {
      setError(ar ? 'كمّل العنوان والتعليمات وطرفي كل مثال.' : 'Complete the title, instruction and both parts of each example.');
      return;
    }
    if (payload.examples.some(pair => typeof pair !== 'string' && /@|(?:[0-9٠-٩][\s().+-]*){8}|https?:\/\/|\[image\s*:/i.test(pair.customer + ' ' + pair.reply))) {
      setError(ar ? 'احذف بيانات التواصل والروابط من الأمثلة.' : 'Remove contact details and links from your examples.');
      return;
    }
    setError('');
    try {
      await onSave(payload);
      onClose();
    } catch {
      setError(ar ? 'تعذّر الحفظ. راجع الأمثلة وصلاحية التعديل ثم حاول تاني.' : 'Could not save. Check your examples and edit permission, then retry.');
    }
  };
  return (
    <dialog ref={dialog} dir={ar ? 'rtl' : 'ltr'} aria-labelledby="training-editor-title"
      onCancel={e => { e.preventDefault(); if (!saving) onClose(); }}
      className="m-auto w-[min(680px,95vw)] max-h-[92dvh] rounded-2xl bg-surface-card text-primary border border-white/10 shadow-2xl backdrop:bg-black/70">
      <form onSubmit={submit}>
        <div className="sticky top-0 z-10 flex items-center justify-between border-b border-white/10 bg-surface-card p-4">
          <h2 id="training-editor-title" className="text-lg font-bold">
            {instruction?.id ? (ar ? 'تعديل قاعدة التدريب' : 'Edit training rule') : (ar ? 'قاعدة تدريب جديدة' : 'New training rule')}
          </h2>
          <button type="button" aria-label={ar ? 'إغلاق' : 'Close'} disabled={saving} onClick={onClose} className="p-2"><X size={18} /></button>
        </div>
        <div className="space-y-5 p-4 sm:p-6">
          <div className="grid grid-cols-[minmax(0,1fr)_6rem] gap-3">
            <label className="text-sm font-semibold">{ar ? 'عنوان القاعدة' : 'Rule title'}
              <input required dir="auto" className={inputStyle + ' mt-2'} maxLength={255} value={form.title}
                placeholder={ar ? 'مثلاً، اختيار المقاس' : 'e.g. Choosing a size'} onChange={e => field('title', e.target.value)} />
            </label>
            <label className="text-sm font-semibold">{ar ? 'الأولوية' : 'Priority'}
              <input required type="number" min="0" max="100" className={inputStyle + ' mt-2'} value={form.priority}
                onChange={e => field('priority', e.target.value === '' ? '' : Number(e.target.value))} />
            </label>
          </div>
          <label className="block text-sm font-semibold">{ar ? 'المساعد يتصرف إزاي؟' : 'How should the assistant respond?'}
            <textarea required dir="auto" className={inputStyle + ' mt-2'} rows={3} maxLength={1500} value={form.instruction}
              placeholder={ar ? 'اسأل عن الموديل وراجع جدول المقاسات قبل الترشيح.' : 'Ask which style they want and check its size chart.'}
              onChange={e => field('instruction', e.target.value)} />
          </label>
          <Scope label={ar ? 'القنوات' : 'Channels'} choices={channels} selected={form.active_for_platforms} ar={ar}
            onChange={v => field('active_for_platforms', v)} />
          <Scope label={ar ? 'المواضيع' : 'Topics'} choices={topicLabels(ar)} selected={form.active_for_topics} ar={ar}
            onChange={v => field('active_for_topics', v)} />
          <div className="space-y-3 border-t border-white/10 pt-4">
            <h3 className="font-bold">{ar ? 'أمثلة المحادثات' : 'Conversation examples'} · {form.examples.length}/10</h3>
            <p className="text-xs text-secondary leading-5">{ar ? 'اكتب السؤال بأكتر من صيغة مع الرد المناسب. تجنب البيانات الشخصية والأسعار المتغيرة.' : 'Try several phrasings with a preferred reply for each. Leave out personal details and changing prices.'}</p>
            {form.examples.map((pair, i) => (
              <div key={i} ref={i === form.examples.length - 1 ? tail : null} className="rounded-xl border border-white/10 p-3 bg-surface-subtle space-y-2">
                <div className="flex justify-between items-center">
                  <span className="text-xs text-brand-accent font-semibold">{ar ? 'مثال' : 'Example'} {i + 1}</span>
                  <button type="button" aria-label={ar ? 'حذف المثال' : 'Remove example'} className="p-1 text-secondary hover:text-status-danger"
                    onClick={() => field('examples', form.examples.filter((_, n) => n !== i))}><Trash2 size={15} /></button>
                </div>
                {pair.legacy && !pair.customer && <p className="text-xs text-status-warning">{ar ? 'أضف سؤال عشان المثال القديم يدخل التدريب.' : 'Add a question to include this older reply in training.'}</p>}
                <input required={!pair.legacy} aria-label={ar ? 'رسالة العميل' : 'Customer message'} dir="auto" maxLength={300} className={inputStyle}
                  placeholder={ar ? 'رسالة العميل' : 'Customer message'} value={pair.customer} onChange={e => updatePair(i, 'customer', e.target.value)} />
                <textarea required aria-label={ar ? 'الرد المفضل' : 'Preferred reply'} dir="auto" rows={2} maxLength={600} className={inputStyle}
                  placeholder={ar ? 'الرد المفضل' : 'Preferred reply'} value={pair.reply} onChange={e => updatePair(i, 'reply', e.target.value)} />
              </div>
            ))}
            <Button variant="outline" size="sm" leftIcon={Plus} disabled={form.examples.length >= 10} onClick={add}>
              {ar ? 'إضافة مثال' : 'Add example'}
            </Button>
          </div>
        </div>
        <div className="sticky bottom-0 bg-surface-card border-t border-white/10 p-4">
          {error && <p role="alert" className="text-status-danger mb-3 text-sm">{error}</p>}
          <div className="flex items-center gap-3 justify-between flex-wrap">
            <label className="flex items-center gap-2 text-sm">
              <input type="checkbox" checked={form.is_active} onChange={e => field('is_active', e.target.checked)} />
              {ar ? 'تفعيل بعد الحفظ' : 'Active after saving'}
            </label>
            <Button type="submit" isLoading={saving}>{ar ? 'حفظ القاعدة' : 'Save rule'}</Button>
          </div>
        </div>
      </form>
    </dialog>
  );
}
