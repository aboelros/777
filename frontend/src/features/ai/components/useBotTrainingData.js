import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { toast } from 'sonner';
import api from '../../../services/api';
import { useTranslation } from '@/lib/translations';

export function useBotTrainingData(currentProject, activeTab) {
  const queryClient = useQueryClient();
  const projectId = currentProject?.id;

  const ar = useTranslation().language === 'ar';
  const instructionsQuery = useQuery({
    queryKey: ['bot-instructions', projectId],
    queryFn: () => api.botTraining.getInstructions(projectId),
    enabled: !!projectId && ['instructions', 'knowledge'].includes(activeTab),
  });
  const instructions = instructionsQuery.data?.instructions || [];
  const saved = async () => {
    await queryClient.invalidateQueries({ queryKey: ['bot-instructions', projectId] });
    toast.success(ar ? 'تم تحديث التدريب' : 'Training updated');
  };
  const failed = () => toast.error(ar ? 'تعذّر تحديث التدريب. حاول مرة تانية.' : 'Training update failed. Please retry.');
  const createInstructionMutation = useMutation({
    mutationFn: data => api.botTraining.createInstruction(projectId, data), onSuccess: saved,
  });
  const updateInstructionMutation = useMutation({
    mutationFn: ({ id, data }) => api.botTraining.updateInstruction(projectId, id, data), onSuccess: saved,
  });
  const deleteInstructionMutation = useMutation({
    mutationFn: id => api.botTraining.deleteInstruction(projectId, id), onSuccess: saved, onError: failed,
  });
  const seedMutation = useMutation({
    mutationFn: () => api.botTraining.seedInstructions(projectId), onSuccess: saved, onError: failed,
  });

  // Knowledge queries & mutations
  const { data: knowledgeData, isLoading: isLoadingKnowledge } = useQuery({
    queryKey: ['knowledge-base', projectId],
    queryFn: () => api.knowledge.list(projectId),
    enabled: !!projectId && activeTab === 'knowledge',
  });
  const knowledgeItems = knowledgeData || [];

  const createKnowledgeMutation = useMutation({
    mutationFn: (data) => api.knowledge.create(projectId, data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['knowledge-base', projectId] });
      toast.success('تمت إضافة عنصر المعرفة بنجاح!');
    },
    onError: () => toast.error('فشل في إضافة عنصر المعرفة'),
  });

  const updateKnowledgeMutation = useMutation({
    mutationFn: ({ id, data }) => api.knowledge.update(projectId, id, data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['knowledge-base', projectId] });
      toast.success('تم تحديث عنصر المعرفة بنجاح!');
    },
    onError: () => toast.error('فشل في تحديث عنصر المعرفة'),
  });

  const deleteKnowledgeMutation = useMutation({
    mutationFn: (id) => api.knowledge.delete(projectId, id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['knowledge-base', projectId] });
      toast.success('تم حذف عنصر المعرفة!');
    },
    onError: () => toast.error('فشل في حذف عنصر المعرفة'),
  });

  return {
    instructions,
    instructionsQuery,
    canEdit: instructionsQuery.data?.can_edit === true,
    createInstructionMutation,
    updateInstructionMutation,
    deleteInstructionMutation,
    seedMutation,
    knowledgeItems,
    isLoadingKnowledge,
    createKnowledgeMutation,
    updateKnowledgeMutation,
    deleteKnowledgeMutation,
  };
}
