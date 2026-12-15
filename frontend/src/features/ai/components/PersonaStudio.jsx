import React, { useState, useEffect } from 'react';
import {
  Sparkles, Save, UploadCloud, History, Play, Languages, User
} from 'lucide-react';
import { toast } from 'sonner';
import Button from '@/components/ui/Button';
import Input from '@/components/ui/Input';
import api from '@/services/api';
import PersonaPreviewDrawer from './PersonaPreviewDrawer';
import PersonaVersionHistoryModal from './PersonaVersionHistoryModal';
import PersonaPersonalitySliders from './PersonaPersonalitySliders';
import PersonaSalesObjectives from './PersonaSalesObjectives';

const DIALECTS = [
  { id: 'egyptian_arabic', name: 'لهجة مصرية عامية (موصى بها)', badge: 'افتراضي مصر', desc: 'ودودة، معاصرة، وطبيعية جداً في البيع اليومي' },
  { id: 'gulf_arabic', name: 'لهجة خليجية راقية', badge: 'الخليج', desc: 'مهذبة ومرحبة (أبشر، يا هلا والله)' },
  { id: 'levantine_arabic', name: 'لهجة شامية لطيفة', badge: 'بلاد الشام', desc: 'لطيفة وجذابة (أهلاً وسهلاً، تكرم)' },
  { id: 'modern_standard_arabic', name: 'عربية فصحى مبسطة', badge: 'رسمي', desc: 'واضحة وخالية من التكلف للمؤسسات' },
  { id: 'english_us', name: 'English (US)', badge: 'Global', desc: 'Direct, modern, and engaging American English' },
  { id: 'english_uk', name: 'English (UK)', badge: 'Formal', desc: 'Polite, refined, and courteous British tone' },
];

export default function PersonaStudio({ project }) {
  const [persona, setPersona] = useState(null);
  const [isLoading, setIsLoading] = useState(true);
  const [isSavingDraft, setIsSavingDraft] = useState(false);
  const [isPublishing, setIsPublishing] = useState(false);
  const [showPreview, setShowPreview] = useState(false);
  const [showHistory, setShowHistory] = useState(false);

  const [form, setForm] = useState({
    name: 'Alex',
    role_title: 'مستشار مبيعات',
    brand_name: '',
    brand_bio: '',
    industry: 'ecommerce',
    primary_language: 'ar',
    preferred_dialect: 'egyptian_arabic',
    formality_level: 3,
    personality_traits: { friendliness: 4, enthusiasm: 4, conciseness: 3, humor: 2, premium: 3 },
    sales_objectives: {
      lead_qualification: true, product_discovery: true, conversion: true,
      upselling: true, cross_selling: true, cart_recovery: true, customer_support: true, retention: true
    },
    objection_guidelines: '',
    system_instructions: ''
  });

  useEffect(() => {
    if (project?.id) loadPersona();
  }, [project?.id]);

  const loadPersona = async () => {
    try {
      setIsLoading(true);
      const data = await api.persona.get(project.id);
      setPersona(data);
      const draft = data.draft_config || {};
      setForm({
        name: draft.name ?? data.name,
        role_title: draft.role_title ?? data.role_title,
        brand_name: draft.brand_name ?? data.brand_name ?? '',
        brand_bio: draft.brand_bio ?? data.brand_bio ?? '',
        industry: draft.industry ?? data.industry,
        primary_language: draft.primary_language ?? data.primary_language,
        preferred_dialect: draft.preferred_dialect ?? data.preferred_dialect,
        formality_level: draft.formality_level ?? data.formality_level,
        personality_traits: draft.personality_traits ?? data.personality_traits,
        sales_objectives: draft.sales_objectives ?? data.sales_objectives,
        objection_guidelines: draft.objection_guidelines ?? data.objection_guidelines ?? '',
        system_instructions: draft.system_instructions ?? data.system_instructions ?? ''
      });
    } catch (err) {
      console.error('Failed to load persona:', err);
      toast.error('فشل في تحميل هوية الذكاء الاصطناعي.');
    } finally {
      setIsLoading(false);
    }
  };

  const handleSaveDraft = async () => {
    try {
      setIsSavingDraft(true);
      const updated = await api.persona.saveDraft(project.id, form);
      setPersona(updated);
      toast.success('تم حفظ المسودة بنجاح! لم يتم تغيير الهوية النشطة حتى الآن.');
    } catch (err) {
      toast.error('فشل في حفظ المسودة.');
    } finally {
      setIsSavingDraft(false);
    }
  };

  const handlePublish = async () => {
    try {
      setIsPublishing(true);
      const summary = prompt('أدخل ملخص التعديل للإصدار الجديد:', 'تحديث نبرة وسمات البيع');
      if (summary === null) return;
      await api.persona.saveDraft(project.id, form);
      const updated = await api.persona.publish(project.id, summary, persona?.version_lock);
      setPersona(updated);
      toast.success(`تم نشر الإصدار v${updated.active_version_number} بنجاح! أصبح نشطاً الآن.`);
    } catch (err) {
      toast.error(err.response?.data?.detail || 'فشل في نشر الإصدار الجديد.');
    } finally {
      setIsPublishing(false);
    }
  };

  if (isLoading) {
    return <div className="p-8 text-center text-slate-400">جاري تحميل استوديو الشخصية الذكية...</div>;
  }

  return (
    <div className="space-y-6">
      {/* Action Header Banner */}
      <div className="p-5 rounded-2xl bg-gradient-to-r from-slate-900 via-indigo-950/40 to-slate-900 border border-white/10 flex flex-col sm:flex-row items-start sm:items-center justify-between gap-4">
        <div className="flex items-center gap-3">
          <span className="p-3 rounded-xl bg-accent-primary/20 text-accent-primary border border-accent-primary/30">
            <User className="w-6 h-6" />
          </span>
          <div>
            <div className="flex items-center gap-2">
              <h2 className="text-lg font-bold text-white">استوديو الشخصية الذكية (AI Persona Studio)</h2>
              <span className="px-2.5 py-0.5 rounded-full text-xs font-bold bg-emerald-500/20 text-emerald-400 border border-emerald-500/30">
                نشط: v{persona?.active_version_number || 1}
              </span>
            </div>
            <p className="text-xs text-slate-400 mt-0.5">تحديد صوت وهوية وسلوك ممثل متجرك بدقة متناهية</p>
          </div>
        </div>

        <div className="flex items-center gap-2 w-full sm:w-auto">
          <Button variant="secondary" size="sm" onClick={() => setShowPreview(true)} className="flex items-center gap-1.5 text-xs">
            <Play className="w-3.5 h-3.5 text-emerald-400" />
            محاكاة ومعاينة
          </Button>
          <Button variant="secondary" size="sm" onClick={() => setShowHistory(true)} className="flex items-center gap-1.5 text-xs">
            <History className="w-3.5 h-3.5" />
            سجل الإصدارات
          </Button>
          <Button variant="ghost" size="sm" onClick={handleSaveDraft} disabled={isSavingDraft} className="flex items-center gap-1.5 text-xs text-slate-300">
            <Save className="w-3.5 h-3.5" />
            {isSavingDraft ? 'جاري الحفظ...' : 'حفظ كمسودة'}
          </Button>
          <Button size="sm" onClick={handlePublish} disabled={isPublishing} className="flex items-center gap-1.5 text-xs bg-emerald-600 hover:bg-emerald-500 text-white">
            <UploadCloud className="w-3.5 h-3.5" />
            {isPublishing ? 'جاري النشر...' : 'نشر كإصدار نشط'}
          </Button>
        </div>
      </div>

      {/* Main Grid: Identity & Dialects */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
        <div className="glass-card p-5 rounded-2xl border border-white/10 space-y-4">
          <h3 className="text-sm font-bold text-white flex items-center gap-2">
            <User className="w-4 h-4 text-accent-primary" />
            الهوية الأساسية للممثل
          </h3>
          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="text-xs text-slate-400 mb-1 block">اسم المساعد</label>
              <Input value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} placeholder="مثال: سارة أو Alex" />
            </div>
            <div>
              <label className="text-xs text-slate-400 mb-1 block">المسمى الوظيفي</label>
              <Input value={form.role_title} onChange={(e) => setForm({ ...form, role_title: e.target.value })} placeholder="مثال: مستشارة أزياء" />
            </div>
          </div>
          <div>
            <label className="text-xs text-slate-400 mb-1 block">اسم العلامة التجارية</label>
            <Input value={form.brand_name} onChange={(e) => setForm({ ...form, brand_name: e.target.value })} placeholder="اسم متجرك الرسمي" />
          </div>
          <div>
            <label className="text-xs text-slate-400 mb-1 block">نبذة تعريفية عن المتجر</label>
            <textarea
              value={form.brand_bio}
              onChange={(e) => setForm({ ...form, brand_bio: e.target.value })}
              rows={2}
              className="w-full bg-white/5 border border-white/10 rounded-xl p-3 text-xs text-white focus:outline-none focus:border-accent-primary"
              placeholder="نبذة موجزة تبرز تميزك وقيمتك التنافسية..."
            />
          </div>
        </div>

        <div className="glass-card p-5 rounded-2xl border border-white/10 space-y-4">
          <h3 className="text-sm font-bold text-white flex items-center gap-2">
            <Languages className="w-4 h-4 text-accent-primary" />
            اللهجة وأسلوب التخاطب (Linguistic Dialect)
          </h3>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
            {DIALECTS.map((d) => {
              const isSelected = form.preferred_dialect === d.id;
              return (
                <button
                  key={d.id}
                  type="button"
                  onClick={() => setForm({ ...form, preferred_dialect: d.id })}
                  className={`p-3 rounded-xl border text-right transition-all flex flex-col justify-between ${
                    isSelected
                      ? 'bg-accent-primary/20 border-accent-primary text-white shadow-lg'
                      : 'bg-white/5 border-white/10 hover:border-white/20 text-slate-300'
                  }`}
                >
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-bold">{d.name}</span>
                    <span className="text-[10px] px-1.5 py-0.5 rounded bg-white/10 text-accent-primary">{d.badge}</span>
                  </div>
                  <p className="text-[11px] text-slate-400 mt-1">{d.desc}</p>
                </button>
              );
            })}
          </div>
        </div>
      </div>

      {/* Sub-components */}
      <PersonaPersonalitySliders form={form} setForm={setForm} />
      <PersonaSalesObjectives form={form} setForm={setForm} />

      {/* Modals */}
      <PersonaPreviewDrawer
        isOpen={showPreview}
        onClose={() => setShowPreview(false)}
        projectId={project.id}
        currentConfig={form}
      />
      <PersonaVersionHistoryModal
        isOpen={showHistory}
        onClose={() => setShowHistory(false)}
        projectId={project.id}
        onRollbackSuccess={loadPersona}
      />
    </div>
  );
}
