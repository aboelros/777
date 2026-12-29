import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { FileText, Plus, Search, Trash2 } from 'lucide-react';
import { toast } from 'sonner';
import Button from '@/components/ui/Button';
import { useTranslation } from '@/lib/translations';
import { botTraining } from '@/services/api/botTraining';
import { inputStyle } from './trainingFields';

export default function LiveSources({ projectId, canEdit, notes }) {
  const ar = useTranslation().language === 'ar';
  const [page, setPage] = useState(0);
  const [title, setTitle] = useState('');
  const [content, setContent] = useState('');
  const [question, setQuestion] = useState('');
  const [editing, setEditing] = useState(false);
  const cache = useQueryClient();
  const docs = useQuery({
    queryKey: ['live-sources', projectId, page],
    queryFn: () => botTraining.sources(projectId, page),
  });
  const test = useMutation({ mutationFn: () => botTraining.retrieve(projectId, question.trim()) });
  const refresh = async () => {
    test.reset();
    setPage(0);
    await cache.invalidateQueries({ queryKey: ['live-sources', projectId] });
  };
  const publish = useMutation({
    mutationFn: () => botTraining.publish(projectId, { title: title.trim(), content: content.trim(), source_type: 'policy' }),
    onSuccess: async doc => {
      await refresh();
      if (!doc.is_active || doc.ingestion_status !== 'indexed') {
        toast.error(ar ? 'المصدر غير مفهرس. راجع حالة المصدر.' : 'This source is not indexed. Check its status.');
        return;
      }
      setTitle(''); setContent(''); setEditing(false);
      toast.success(ar ? 'المصدر متاح للمساعد' : 'Source available to the assistant');
    },
  });
  const withdraw = useMutation({
    mutationFn: id => botTraining.withdraw(projectId, id),
    onSuccess: refresh,
    onError: () => toast.error(ar ? 'تعذر حذف المصدر' : 'Could not delete this source'),
  });
  const busy = publish.isPending || withdraw.isPending || test.isPending;
  const evidence = test.data;
  return (
    <div className="grid grid-cols-1 gap-5 lg:grid-cols-[minmax(0,1.4fr)_minmax(300px,1fr)] items-start">
      <section className="rounded-2xl border border-white/10 bg-surface-card p-5 space-y-4">
        <div className="flex items-center justify-between flex-wrap gap-3">
          <h2 className="font-bold">{ar ? 'مصادر المساعد' : 'Assistant sources'}</h2>
          {canEdit && !editing && <Button size="sm" leftIcon={Plus} onClick={() => setEditing(true)}>{ar ? 'إضافة مصدر' : 'Add source'}</Button>}
        </div>
        <p className="text-sm leading-6 text-secondary">{ar ? 'انشر سياسات المتجر المعتمدة والأسئلة الشائعة هنا. المساعد بيراجع المصادر المفهرسة قبل الرد.' : 'Publish approved policies and FAQs here. The assistant checks indexed sources before responding.'}</p>
        {editing && canEdit && <form className="space-y-3" onSubmit={e => { e.preventDefault(); publish.mutate(); }}>
          {notes.length > 0 && <select className={inputStyle} defaultValue="" aria-label={ar ? 'نسخ ملاحظة' : 'Copy note'} onChange={e => {
            const note = notes.find(n => n.id === e.target.value);
            if (note) { setTitle(note.title); setContent(note.content); }
          }}>
            <option value="">{ar ? 'نسخ من ملاحظة محفوظة' : 'Copy a saved note'}</option>
            {notes.map(n => <option key={n.id} value={n.id}>{n.title}</option>)}
          </select>}
          <input required dir="auto" className={inputStyle} placeholder={ar ? 'عنوان المصدر' : 'Source title'} maxLength={255}
            value={title} onChange={e => setTitle(e.target.value)} />
          <textarea required dir="auto" className={inputStyle} rows={6} minLength={5} maxLength={20000}
            placeholder={ar ? 'اكتب نص السياسة بدون بيانات شخصية' : 'Paste a policy without personal details'}
            value={content} onChange={e => setContent(e.target.value)} />
          <p className="text-xs text-secondary leading-5">{ar ? 'النشر بيفهرس النص باستخدام مزوّد الذكاء الاصطناعي المربوط بالمتجر.' : 'Publishing indexes this text with the store’s configured AI provider.'}</p>
          {publish.isError && <p role="alert" className="text-status-danger text-sm">{ar ? 'فشلت الفهرسة. راجع النص وإعدادات المزوّد.' : 'Indexing failed. Check the text and provider settings.'}</p>}
          <div className="flex gap-2 flex-wrap">
            <Button type="submit" isLoading={publish.isPending} disabled={busy || !title.trim() || content.trim().length < 5}>{ar ? 'نشر المصدر' : 'Publish source'}</Button>
            <Button variant="ghost" disabled={busy} onClick={() => setEditing(false)}>{ar ? 'إلغاء' : 'Cancel'}</Button>
          </div>
        </form>}
        {docs.isLoading && <p role="status">{ar ? 'جاري التحميل…' : 'Loading…'}</p>}
        {docs.isError && <Button onClick={() => docs.refetch()}>{ar ? 'إعادة تحميل المصادر' : 'Reload sources'}</Button>}
        {docs.data?.length === 0 && <p className="text-sm text-secondary">{ar ? 'مفيش مصادر في الصفحة دي.' : 'No sources on this page.'}</p>}
        {docs.data?.map(doc => (
          <div key={doc.id} className="flex items-center gap-3 border-t border-white/10 pt-4">
            <FileText size={18} className="text-brand-accent shrink-0" />
            <div className="flex-1 min-w-0 break-words">
              <p className="font-semibold text-sm" dir="auto">{doc.title}</p>
              <p className="text-xs text-secondary mt-1">{doc.is_active && doc.ingestion_status === 'indexed'
                ? (ar ? 'مفهرس' : 'Indexed') : (ar ? 'غير متاح' : 'Unavailable')}</p>
            </div>
            {canEdit && <Button size="icon" variant="ghost" disabled={busy} aria-label={ar ? 'حذف المصدر' : 'Delete source'} onClick={() => {
              if (window.confirm((ar ? 'حذف المصدر من معرفة المساعد؟ ' : 'Delete this source from the assistant? ') + doc.title)) withdraw.mutate(doc.id);
            }}><Trash2 size={16} /></Button>}
          </div>
        ))}
        {(page > 0 || docs.data?.length === 20) && <div className="flex gap-2">
          <Button variant="outline" disabled={!page} onClick={() => setPage(page - 1)}>{ar ? 'السابق' : 'Previous'}</Button>
          <Button variant="outline" disabled={docs.data?.length !== 20} onClick={() => setPage(page + 1)}>{ar ? 'التالي' : 'Next'}</Button>
        </div>}
      </section>
      <section className="rounded-2xl border border-white/10 bg-surface-card p-5 space-y-4">
        <h2 className="font-bold">{ar ? 'اختبر المصادر' : 'Test sources'}</h2>
        <form onSubmit={e => { e.preventDefault(); test.mutate(); }} className="space-y-3">
          <textarea required maxLength={500} className={inputStyle} rows={3} dir="auto"
            placeholder={ar ? 'مثلاً، الشحن للقاهرة بكام؟' : 'e.g. How much is delivery to Cairo?'} value={question}
            onChange={e => { setQuestion(e.target.value); test.reset(); }} />
          <Button type="submit" variant="secondary" className="w-full" leftIcon={Search} disabled={busy || !question.trim()} isLoading={test.isPending}>
            {ar ? 'بحث في المصادر' : 'Search sources'}
          </Button>
        </form>
        {test.isError && <p role="alert">{ar ? 'تعذّر البحث. جرّب تاني.' : 'Search failed. Please retry.'}</p>}
        {evidence && <div aria-live="polite" className="space-y-3 text-sm">
          <p className="font-semibold">{evidence.is_conflicting ? (ar ? 'المصادر متعارضة' : 'Sources conflict')
            : evidence.has_sufficient_evidence ? (ar ? 'فيه مصدر يدعم الرد' : 'Supporting evidence found')
              : (ar ? 'المعلومات مش كفاية للرد' : 'Insufficient evidence')}</p>
          {evidence.chunks.map(c => <div key={c.chunk_id} className="space-y-2 border-s-2 border-brand-accent ps-3 break-words">
            <p dir="auto" className="text-brand-accent">{c.title}</p>
            <p dir="auto" className="text-secondary leading-6">{c.content.slice(0, 350)}</p>
          </div>)}
        </div>}
      </section>
    </div>
  );
}
