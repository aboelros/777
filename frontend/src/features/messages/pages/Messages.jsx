import { useState, useEffect } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { motion } from 'framer-motion';
import { MessageSquare } from 'lucide-react';
import { toast } from 'sonner';
import ConversationList from '@/features/messages/components/ConversationList';
import MessageFeed from '@/features/messages/components/MessageFeed';
import CustomerDetailSidebar from '@/components/CustomerDetailSidebar';
import CreateOrderModal from '@/components/CreateOrderModal';
import api from '@/services/api';
import { useProjectStore } from '@/store/projectStore';
import { useTranslation } from '@/lib/translations';

export default function Messages() {
  const { currentProject } = useProjectStore();
  const { t } = useTranslation();
  const queryClient = useQueryClient();

  const [selectedConversation, setSelectedConversation] = useState(null);
  const [messageInput, setMessageInput] = useState('');
  const [searchQuery, setSearchQuery] = useState('');
  const [channelFilter, setChannelFilter] = useState('all');
  const [showOrderModal, setShowOrderModal] = useState(false);
  const [showSidebar, setShowSidebar] = useState(false);

  const { data: conversations, isLoading } = useQuery({
    queryKey: ['conversations', currentProject?.id, channelFilter],
    queryFn: async () => {
      if (!currentProject?.id) return [];
      const params = channelFilter === 'all' ? {} : { provider: channelFilter };
      return await api.messages.getConversations(currentProject.id, params);
    },
    enabled: !!currentProject?.id
  });

  useEffect(() => {
    if (!conversations || conversations.length === 0) return;
    if (!selectedConversation) {
      setSelectedConversation(conversations[0]);
      return;
    }
    const updated = conversations.find((c) => c.id === selectedConversation.id);
    if (updated) {
      setSelectedConversation(updated);
    }
  }, [conversations]);

  const { data: messagesData, isLoading: messagesLoading } = useQuery({
    queryKey: ['messages', currentProject?.id, selectedConversation?.id],
    queryFn: async () => {
      if (!currentProject?.id || !selectedConversation?.id) return [];
      return await api.messages.getMessages(currentProject.id, selectedConversation.id);
    },
    enabled: !!currentProject?.id && !!selectedConversation?.id
  });

  const { data: customerProfile } = useQuery({
    queryKey: ['customerProfile', currentProject?.id, selectedConversation?.profile_id],
    queryFn: () => api.messages.getCustomerProfile(currentProject.id, selectedConversation?.profile_id),
    enabled: !!currentProject && !!selectedConversation?.profile_id && showSidebar
  });

  const sendMessageMutation = useMutation({
    mutationFn: (data) => api.messages.send(currentProject?.id, data),
    onSuccess: () => {
      queryClient.invalidateQueries(['messages', currentProject?.id, selectedConversation?.id]);
      queryClient.invalidateQueries(['conversations', currentProject?.id]);
      setMessageInput('');
    },
    onError: (err) => toast.error(err?.message || 'Failed to send message')
  });

  const takeoverMutation = useMutation({
    mutationFn: async ({ profileId, enableAI }) => {
      if (!currentProject?.id || !profileId) {
        throw new Error('Missing customer profile ID');
      }
      return enableAI
        ? api.messages.returnToAI(currentProject.id, profileId)
        : api.messages.takeover(currentProject.id, profileId);
    },
    onSuccess: (res, vars) => {
      queryClient.invalidateQueries(['conversations', currentProject?.id]);
      queryClient.invalidateQueries(['customerProfile', currentProject?.id, vars.profileId]);
      toast.success(vars.enableAI ? 'Conversation returned to AI automation' : 'Human Takeover active — AI paused');
    },
    onError: (err) => toast.error(err?.message || 'Failed to update conversation ownership')
  });

  const aiReplyMutation = useMutation({
    mutationFn: () =>
      api.messages.generateAIReply(currentProject?.id, {
        customer_message: messageInput || selectedConversation?.last_message
      }),
    onSuccess: () => {
      queryClient.invalidateQueries(['messages', currentProject?.id, selectedConversation?.id]);
      toast.success('AI reply drafted');
    },
    onError: () => toast.error('Failed to generate AI reply')
  });

  const handleSendMessage = () => {
    if (!messageInput.trim() || !selectedConversation) return;
    const channel = (selectedConversation.channel || 'whatsapp').toLowerCase();
    sendMessageMutation.mutate({
      recipient: {
        id: selectedConversation.recipient?.id || selectedConversation.customer_id || selectedConversation.id,
        profile_id: selectedConversation.profile_id || selectedConversation.id,
        name: selectedConversation.customer_name,
        phone: selectedConversation.customer_phone,
      },
      content: messageInput.trim(),
      provider: channel === 'meta' ? 'facebook' : channel,
    });
  };

  return (
    <div className="h-full max-h-full w-full flex-1 min-h-0 flex flex-col p-2.5 sm:p-4 overflow-hidden space-y-2.5 sm:space-y-3">
      {/* Title */}
      <div className="flex-shrink-0">
        <h1 className="text-xl sm:text-2xl font-bold flex items-center gap-2.5 text-[var(--color-text-primary)]">
          <MessageSquare className="w-5 h-5 sm:w-6 sm:h-6 text-sky-400" />
          Customer Unified Inbox
        </h1>
        <p className="text-xs text-[var(--color-text-muted)] mt-0.5">
          Real-time omni-channel customer conversations with AI copilot assistance.
        </p>
      </div>

      {/* Main Inbox Panels */}
      <div className="flex-1 min-h-0 h-full max-h-full flex flex-row gap-2.5 sm:gap-3 overflow-hidden">
        <div className="w-56 sm:w-64 md:w-72 lg:w-80 flex-shrink-0 h-full min-h-0 flex flex-col overflow-hidden">
          <ConversationList
            conversations={conversations}
            isLoading={isLoading}
            selectedId={selectedConversation?.id}
            onSelect={setSelectedConversation}
            searchQuery={searchQuery}
            setSearchQuery={setSearchQuery}
            channelFilter={channelFilter}
            setChannelFilter={setChannelFilter}
            t={t}
          />
        </div>

        <div className="flex-1 min-w-0 h-full min-h-0 flex flex-col overflow-hidden">
          <MessageFeed
            conversation={selectedConversation}
            messages={messagesData}
            isLoading={messagesLoading}
            messageInput={messageInput}
            setMessageInput={setMessageInput}
            onSendMessage={handleSendMessage}
            onAIReply={() => aiReplyMutation.mutate()}
            isAISending={aiReplyMutation.isPending}
            onTakeover={() => takeoverMutation.mutate({ profileId: selectedConversation?.profile_id, enableAI: false })}
            onReturnToAI={() => takeoverMutation.mutate({ profileId: selectedConversation?.profile_id, enableAI: true })}
            isTakeoverPending={takeoverMutation.isPending}
            onToggleSidebar={() => setShowSidebar(!showSidebar)}
            t={t}
          />
        </div>
      </div>

      {/* Slide-over Customer Profile */}
      {showSidebar && selectedConversation && (
        <CustomerDetailSidebar
          customer={customerProfile || selectedConversation}
          onClose={() => setShowSidebar(false)}
          onToggleAI={() =>
            takeoverMutation.mutate({
              profileId: selectedConversation?.profile_id,
              enableAI: !(customerProfile?.ai_enabled ?? selectedConversation?.ai_enabled ?? true),
            })
          }
        />
      )}

      {/* Create Order Modal */}
      {showOrderModal && (
        <CreateOrderModal
          isOpen={showOrderModal}
          onClose={() => setShowOrderModal(false)}
          customer={selectedConversation}
        />
      )}
    </div>
  );
}
