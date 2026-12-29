import { useState } from 'react';
import { toast } from 'sonner';
import {
  GraduationCap, Plus, Search, BookOpen,
  Sparkles, User, Wrench
} from 'lucide-react';
import { useProjectStore } from '@/store/projectStore';
import { useTranslation } from '@/lib/translations';
import Button from '@/components/ui/Button';
import Input from '@/components/ui/Input';
import { NoProjectState } from '@/components/ui/EmptyState';

import PersonaSettingsTab from '../components/PersonaSettingsTab';
import InstructionsTab from '../components/InstructionsTab';
import ToolsTab from '../components/ToolsTab';
import KnowledgeTab from '../components/KnowledgeTab';
import InstructionModal from '../components/InstructionModal';
import KnowledgeModal from '../components/KnowledgeModal';
import LiveSources from '../components/LiveSources';
import { useBotTrainingData } from '../components/useBotTrainingData';

export default function BotTraining() {
  const { currentProject } = useProjectStore();
  const { t } = useTranslation();
  if (!currentProject) return <NoProjectState subtitle={t('bot_training.subtitle')} />;
  return <TrainingWorkspace key={currentProject.id} currentProject={currentProject} />;
}

function TrainingWorkspace({ currentProject }) {
  const { t, language } = useTranslation();
  const ar = language === 'ar';
  const [searchTerm, setSearchTerm] = useState('');
  const [activeTab, setActiveTab] = useState('instructions');

  const [showAddModal, setShowAddModal] = useState(false);
  const [editingInstruction, setEditingInstruction] = useState(null);
  const [editingKnowledge, setEditingKnowledge] = useState(null);

  const {
    instructions, instructionsQuery, canEdit,
    createInstructionMutation,
    updateInstructionMutation,
    deleteInstructionMutation,
    seedMutation,
    knowledgeItems,
    createKnowledgeMutation,
    updateKnowledgeMutation,
    deleteKnowledgeMutation,
  } = useBotTrainingData(currentProject, activeTab);

  const busy = [createInstructionMutation, updateInstructionMutation, deleteInstructionMutation, seedMutation]
    .some(mutation => mutation.isPending);
  const filteredKnowledge = knowledgeItems.filter(
    (k) => k.title.toLowerCase().includes(searchTerm.toLowerCase()) || k.content.toLowerCase().includes(searchTerm.toLowerCase())
  );

  const TABS = [
    { id: 'instructions', label: t('bot_training.tabs.instructions') || 'AI Instructions', icon: Sparkles },
    { id: 'persona', label: t('bot_training.tabs.persona'), icon: User },
    { id: 'tools', label: t('bot_training.tabs.tools') || 'AI Tools & Capabilities', icon: Wrench },
    { id: 'knowledge', label: t('bot_training.tabs.knowledge') || 'Knowledge Base (RAG)', icon: BookOpen },
  ];

  return (
    <div className="mx-auto w-full min-w-0 max-w-7xl px-4 py-6 md:px-7 space-y-6">
      <div className="flex flex-col md:flex-row md:items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold flex items-center gap-3 text-primary tracking-tight">
            <span className="p-2.5 rounded-xl bg-brand-primary/10 border border-brand-primary/20 text-brand-primary">
              <GraduationCap className="w-6 h-6" />
            </span>
            {t('bot_training.title')}
          </h1>
          <p className="text-sm text-secondary mt-1">{t('bot_training.subtitle')}</p>
        </div>

        <div className="flex items-center gap-2">
          {activeTab === 'instructions' && canEdit && (
            <Button
              onClick={() => setEditingInstruction({})}
              disabled={busy}
              variant="primary"
              leftIcon={Plus}
            >
              {t('bot_training.buttons.add_instruction') || 'Add Instruction'}
            </Button>
          )}
        </div>
      </div>

      <div className="grid grid-cols-2 lg:grid-cols-4 gap-2 border-b border-white/10 pb-2">
        {TABS.map((tab) => {
          const Icon = tab.icon;
          const isActive = activeTab === tab.id;
          return (
            <button
              key={tab.id}
              aria-pressed={isActive}
              onClick={() => { setActiveTab(tab.id); setSearchTerm(''); }}
              className={`flex items-center justify-center gap-2 px-2 py-2.5 rounded-xl text-xs sm:text-sm font-semibold transition-colors border border-transparent ${
                isActive ? 'text-primary bg-brand-accent/10 border-brand-accent/30' : 'text-muted hover:text-primary hover:bg-surface-subtle/50'
              }`}
            >
              <Icon className={`w-4 h-4 shrink-0 ${isActive ? 'text-brand-primary' : ''}`} />
              {tab.label}
            </button>
          );
        })}
      </div>

      {activeTab === 'persona' && <PersonaSettingsTab />}

      {activeTab === 'instructions' && (
        instructionsQuery.isLoading ? <p role="status">{ar ? 'تحميل التدريب…' : 'Loading training…'}</p>
          : instructionsQuery.isError ? <Button onClick={() => instructionsQuery.refetch()}>{ar ? 'تعذّر التحميل، حاول تاني' : 'Could not load training. Retry'}</Button>
            : <InstructionsTab
              projectId={currentProject.id} instructions={instructions} canEdit={canEdit}
              revision={instructionsQuery.dataUpdatedAt} busy={busy}
              onAdd={setEditingInstruction} onEdit={setEditingInstruction}
              onToggle={r => updateInstructionMutation.mutate({ id: r.id, data: { is_active: !r.is_active } }, {
                onError: () => toast.error(ar ? 'تعذّر تغيير الحالة' : 'Could not change status'),
              })}
              onDelete={id => {
                if (window.confirm(ar ? 'حذف القاعدة وكل أمثلتها؟' : 'Delete this rule and its examples?')) {
                  deleteInstructionMutation.mutate(id);
                }
              }}
              onSeed={() => seedMutation.mutate()}
            />
      )}

      {activeTab === 'tools' && <ToolsTab />}

      {activeTab === 'knowledge' && (
        <>
          <LiveSources projectId={currentProject.id} canEdit={canEdit} notes={knowledgeItems} />
          {knowledgeItems.length > 0 && canEdit && <details className="space-y-4">
            <summary className="text-secondary cursor-pointer">{ar ? 'الملاحظات السابقة' : 'Previous notes'} · {knowledgeItems.length}</summary>
            <p className="text-sm text-secondary">{ar ? 'لن تُنشر الملاحظات تلقائيًا. انسخ الملاحظة في «إضافة مصدر» وراجعها قبل نشرها.' : 'Notes are not automatically published. Copy a note in Add source and review it before publishing.'}</p>
            <div className="glass-panel p-3 rounded-2xl border border-white/10">
              <Input
                icon={Search}
                placeholder={t('bot_training.search_placeholder') || 'Filter entries...'}
                value={searchTerm}
                onChange={(e) => setSearchTerm(e.target.value)}
              />
            </div>
            <KnowledgeTab
              items={filteredKnowledge}
              onAdd={() => setShowAddModal(true)}
              onEdit={(item) => setEditingKnowledge(item)}
              onDelete={(id) => {
                if (window.confirm(ar ? 'حذف الملاحظة؟' : 'Delete this note?')) {
                  deleteKnowledgeMutation.mutate(id);
                }
              }}
              onApplyTemplate={(tmpl) => setEditingKnowledge({ ...tmpl, is_active: true })}
            />
          </details>}
        </>
      )}

      {editingInstruction && canEdit && <InstructionModal
        instruction={editingInstruction}
        saving={busy}
        onClose={() => setEditingInstruction(null)}
        onSave={data => editingInstruction.id
          ? updateInstructionMutation.mutateAsync({ id: editingInstruction.id, data })
          : createInstructionMutation.mutateAsync(data)}
      />}

      <KnowledgeModal
        show={(showAddModal && activeTab === 'knowledge') || !!editingKnowledge}
        item={editingKnowledge}
        onClose={() => {
          setShowAddModal(false);
          setEditingKnowledge(null);
        }}
        onSave={(data) => {
          if (editingKnowledge && editingKnowledge.id) {
            updateKnowledgeMutation.mutate({ id: editingKnowledge.id, data }, { onSuccess: () => setEditingKnowledge(null) });
          } else {
            createKnowledgeMutation.mutate(data, { onSuccess: () => { setShowAddModal(false); setEditingKnowledge(null); } });
          }
        }}
      />

    </div>
  );
}
