import { useState } from 'react';
import { useMutation } from '@tanstack/react-query';
import { BookOpenCheck, Check, Pencil, Play, Plus, Search, Sparkles, Trash2 } from 'lucide-react';
import { useTranslation } from '@/lib/translations';
import Button from '@/components/ui/Button';
import { botTraining } from '@/services/api/botTraining';
import { channels, topicLabels, inputStyle, ruleMatches, toPair } from './trainingFields';

function TrainingCheck({ projectId, rules, ar, canEdit, onEdit, onAdd }) {
  const [channel, setChannel] = useState('whatsapp');
  const [message, setMessage] = useState('');
  const preview = useMutation({ mutationFn: () => botTraining.preview(projectId, { channel, message: message.trim() }) });
  const evaluate = useMutation({ mutationFn: () => botTraining.evaluate(projectId, channel) });
  const result = preview.data;
  const checks = evaluate.data?.checks || [];
  const issues = checks.filter(c => c.outcome !== 'correct');
  const rule = id => rules.find(r => r.id === id);
  const reasons = ar ? {
    conflict: 'ردود متعارضة', needs_example: 'أضف صياغة تانية', no_match: 'مفيش مثال قريب',
    ambiguous: 'أمثلة متشابهة', wrong_rule: 'اختار قاعدة تانية', topic_mismatch: 'السؤال خارج المواضيع المحددة',
  } : {
    conflict: 'Conflicting replies', needs_example: 'Add another phrasing', no_match: 'No close match',
    ambiguous: 'Ambiguous examples', wrong_rule: 'Another rule matched', topic_mismatch: 'Outside the selected topics',
  };

  return (
    <aside className={`rounded-2xl border border-white/10 bg-surface-card p-5 space-y-4 min-w-0 ${rules.length ? 'order-first lg:order-none' : ''}`}>
      <div className="flex gap-2 items-center font-bold">
        <BookOpenCheck size={19} className="text-brand-accent" />
        <h2>{ar ? 'اختبار التدريب' : 'Test training'}</h2>
      </div>
      <p className="text-secondary text-sm leading-6">{ar ? 'جرّب أول رسالة وشوف القواعد والمثال اللي هيوصلوا للمساعد. الاختبار مش بيبعت رسائل للعملاء.' : 'See which rules and example the assistant gets on a first message. Nothing is sent to customers.'}</p>
      <select className={inputStyle} aria-label={ar ? 'قناة الاختبار' : 'Test channel'} value={channel}
        onChange={e => { setChannel(e.target.value); preview.reset(); evaluate.reset(); }}>
        {Object.entries(channels).map(([key, name]) => <option key={key} value={key}>{name}</option>)}
      </select>
      <form className="space-y-2" onSubmit={e => { e.preventDefault(); if (message.trim()) preview.mutate(); }}>
        <textarea className={inputStyle} dir="auto" rows={3} maxLength={800} value={message}
          aria-label={ar ? 'رسالة الاختبار' : 'Test message'} placeholder={ar ? 'مثلاً، التوصيل بكام؟' : 'e.g. How much is delivery?'}
          onChange={e => { setMessage(e.target.value); preview.reset(); }} />
        <Button type="submit" leftIcon={Play} variant="secondary" className="w-full" isLoading={preview.isPending}
          disabled={!message.trim()}>{ar ? 'جرّب الرسالة' : 'Test message'}</Button>
      </form>
      {result && <div aria-live="polite" className="rounded-xl p-4 bg-brand-accent/5 border border-brand-accent/25 text-sm space-y-3 break-words">
        {result.route === 'model' ? <>
          <p className="text-xs font-bold text-brand-accent">{ar ? 'القواعد المطبقة' : 'Matching rules'} · {result.rules.length}</p>
          {result.rules.map(r => <div key={r.id} className="font-medium" dir="auto">{r.title}</div>)}
          {result.example ? <>
            <p className="text-xs text-secondary">{ar ? 'أقرب مثال معتمد' : 'Closest approved example'}</p>
            <p dir="auto" className="text-secondary">{result.example.customer}</p>
            <p dir="auto" className="leading-6">{result.example.reply}</p>
            {canEdit && <Button variant="link" size="sm" onClick={() => onEdit(rule(result.example.rule))}>{ar ? 'تعديل المثال' : 'Edit example'}</Button>}
          </> : <>
            <p>{reasons[result.reason]}</p>
            {canEdit && message.trim().length <= 300 && <Button variant="outline" size="sm" leftIcon={Plus}
              onClick={() => onAdd({ examples: [{ customer: message.trim(), reply: '' }], active_for_platforms: [channel] })}>
              {ar ? 'درّب على الرسالة' : 'Teach this message'}
            </Button>}
          </>}
        </> : result.route === 'catalog' ? <>
          <p className="text-brand-accent text-xs">{ar ? 'رد مباشر من الكتالوج' : 'Direct catalogue reply'}</p>
          <p dir="auto" className="whitespace-pre-line">{result.reply}</p>
        </> : <p>{result.route === 'reset' ? (ar ? 'بداية محادثة جديدة' : 'Conversation reset') : (ar ? 'يحتاج لمراجعة بشرية' : 'Needs human review')}</p>}
      </div>}
      <div className="border-t border-white/10 pt-4 space-y-3">
        <p className="text-xs text-secondary leading-5">{ar ? 'بنستبعد كل سؤال بالتناوب ونقيس هل باقي الأمثلة بتختار قاعدته الصح على القناة دي.' : 'Each question is held out in turn to check if the other examples identify its rule on this channel.'}</p>
        <Button variant="outline" className="w-full" isLoading={evaluate.isPending} onClick={() => evaluate.mutate()}>
          {ar ? 'فحص الأمثلة' : 'Check examples'}
        </Button>
        {evaluate.data && <div aria-live="polite" className="text-sm space-y-2">
          {checks.length ? <p className="flex items-center gap-1 font-semibold"><Check size={16} className="text-status-success" />
            {ar ? 'اختيار صحيح' : 'Correct rule'} · {checks.length - issues.length} / {checks.length}
          </p> : <p>{ar ? 'مفيش أمثلة مفعّلة للقناة دي.' : 'No active examples on this channel.'}</p>}
          {issues.map((c, i) => <button key={i} className="block w-full text-start border-s-2 border-status-warning ps-3 py-1 break-words"
            disabled={!canEdit} onClick={() => onEdit(rule(c.rule))}>
            <span className="text-xs text-status-warning">{reasons[c.outcome]}</span>
            <span className="block" dir="auto">{c.customer}</span>
          </button>)}
        </div>}
      </div>
      {(preview.isError || evaluate.isError) && <p role="alert" className="text-status-danger text-sm">
        {ar ? 'الاختبار ما اكتملش. حاول مرة تانية.' : 'The test failed. Please try again.'}
      </p>}
    </aside>
  );
}

export default function InstructionsTab({ projectId, revision, instructions, canEdit, onAdd, onEdit, onDelete, onToggle, onSeed, busy }) {
  const { language } = useTranslation();
  const ar = language === 'ar';
  const [search, setSearch] = useState('');
  const shown = instructions.filter(r => ruleMatches(r, search));
  const active = instructions.filter(r => r.is_active);
  const count = active.flatMap(r => r.examples || []).filter(p => toPair(p).customer).length;
  const topics = topicLabels(ar);
  return (
    <div className="grid grid-cols-1 gap-5 items-start lg:grid-cols-[minmax(0,1.55fr)_minmax(300px,1fr)]">
      <section className="min-w-0 space-y-4">
        <div className="flex justify-between items-center gap-3 flex-wrap">
          <h2 className="text-sm font-bold">{ar ? 'قواعد مفعّلة' : 'Active rules'} · {active.length}
            <span className="mx-3 text-muted">/</span>{ar ? 'أمثلة' : 'Examples'} · {count}</h2>
          {instructions.length > 0 && <label className="relative min-w-0 w-full sm:w-auto sm:flex-1 max-w-sm">
            <Search size={15} className="absolute start-3 top-3.5 text-muted" />
            <input className={inputStyle + ' ps-9'} placeholder={ar ? 'ابحث في القواعد والأمثلة' : 'Search rules and examples'}
              value={search} onChange={e => setSearch(e.target.value)} />
          </label>}
        </div>
        {!canEdit && <p className="text-sm text-secondary">{ar ? 'تعديل التدريب متاح للمالك والمديرين.' : 'Owners and admins can edit training.'}</p>}
        {!instructions.length ? (
          <div className="rounded-2xl border border-white/10 bg-surface-card px-6 py-10 text-center">
            <div className="p-4 w-fit mx-auto rounded-2xl bg-brand-accent/10 text-brand-accent"><Sparkles size={26} /></div>
            <h3 className="font-bold mt-5 text-lg">{ar ? 'علّم المساعد أسلوب متجرك' : 'Teach your assistant how to reply'}</h3>
            <p className="text-secondary max-w-md mx-auto mt-2 text-sm leading-6">
              {ar ? 'ابدأ بخمس قواعد و٢٤ مثال بالعربي والإنجليزي عن التوصيل والمقاسات والاسترجاع والميزانية والشكاوى.' : 'Start with five rules and 24 Arabic and English examples for delivery, sizing, returns, budgets and complaints.'}
            </p>
            {canEdit && <Button className="mt-5" isLoading={busy} onClick={onSeed} leftIcon={Plus}>
              {ar ? 'إضافة وتفعيل الأمثلة الجاهزة' : 'Add and activate starter examples'}
            </Button>}
          </div>
        ) : !shown.length ? <p className="py-8 text-secondary">{ar ? 'مفيش نتائج مطابقة.' : 'No matching rules.'}</p> : shown.map(r => (
          <article key={r.id} className="rounded-2xl border border-white/10 p-5 bg-surface-card space-y-3 break-words">
            <div className="flex items-center gap-2 justify-between">
              <h3 className="font-bold min-w-0" dir="auto">{r.title}</h3>
              <button disabled={busy || !canEdit} role="switch" aria-checked={r.is_active}
                onClick={() => onToggle(r)} className={`flex items-center gap-2 text-xs py-1.5 rounded-full px-3 shrink-0 ${r.is_active ? 'bg-status-success/10 text-status-success' : 'text-secondary bg-surface-subtle'}`}>
                <span className="w-1.5 h-1.5 bg-current rounded-full" />
                {r.is_active ? (ar ? 'مفعّلة' : 'Active') : (ar ? 'متوقفة' : 'Paused')}
              </button>
            </div>
            <p dir="auto" className="text-sm text-secondary leading-6 line-clamp-3">{r.instruction}</p>
            <div className="flex flex-wrap items-center gap-2 text-xs text-secondary">
              <span className="text-brand-accent">{ar ? 'أمثلة' : 'Examples'} · {(r.examples || []).filter(p => toPair(p).customer).length}</span>
              {[...(r.active_for_platforms || []), ...(r.active_for_topics || [])].filter(k => k !== 'all').map(k =>
                <span key={k} className="bg-surface-subtle rounded-md px-2 py-1">{topics[k] || channels[k] || k}</span>)}
              <span className="ms-auto">{ar ? 'أولوية' : 'Priority'} · {r.priority}</span>
            </div>
            {canEdit && <div className="border-t border-white/10 pt-3 flex gap-2">
              <Button variant="outline" size="sm" leftIcon={Pencil} onClick={() => onEdit(r)} disabled={busy}>{ar ? 'تعديل' : 'Edit rule'}</Button>
              <Button className="ms-auto" variant="ghost" size="sm" leftIcon={Trash2} disabled={busy} onClick={() => onDelete(r.id)}>
                {ar ? 'حذف' : 'Delete'}
              </Button>
            </div>}
          </article>
        ))}
      </section>
      <TrainingCheck key={revision} projectId={projectId} rules={instructions} ar={ar} canEdit={canEdit} onEdit={onEdit} onAdd={onAdd} />
    </div>
  );
}
