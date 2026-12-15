import React, { useRef, useEffect } from 'react';
import PropTypes from 'prop-types';
import { Send, Bot, Sparkles, Info, UserCheck } from 'lucide-react';
import Button from '@/components/ui/Button';
import MessageItem from '@/features/messages/components/MessageItem';

/**
 * MessageFeed - Center panel displaying customer chat history, AI copilot actions, Human Takeover controls, and response input
 */
export default function MessageFeed({
  conversation,
  messages,
  isLoading,
  messageInput,
  setMessageInput,
  onSendMessage,
  onAIReply,
  isAISending,
  onTakeover,
  onReturnToAI,
  isTakeoverPending,
  onToggleSidebar,
  t
}) {
  const scrollRef = useRef(null);

  useEffect(() => {
    if (scrollRef.current) {
      requestAnimationFrame(() => {
        if (scrollRef.current) {
          scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
        }
      });
    }
  }, [messages, conversation?.id]);

  if (!conversation) {
    return (
      <div className="h-full w-full flex flex-col items-center justify-center p-8 text-center border border-white/10 rounded-2xl bg-[#0c1326]/85 backdrop-blur-2xl shadow-2xl relative overflow-hidden">
        <div className="w-12 h-12 rounded-2xl bg-sky-500/10 border border-sky-500/20 text-sky-400 flex items-center justify-center mx-auto mb-3">
          <Bot className="w-6 h-6" />
        </div>
        <h3 className="text-base font-semibold text-[var(--color-text-primary)]">Select a Conversation</h3>
        <p className="text-xs text-[var(--color-text-muted)] mt-1">
          Choose a customer thread from the left sidebar to start messaging.
        </p>
      </div>
    );
  }

  const handleKeyDown = (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      if (messageInput.trim()) onSendMessage();
    }
  };

  const customerAvatar = conversation.customer_avatar || conversation.avatar_url || null;
  const ownershipState = conversation.ownership_state || (conversation.ai_enabled === false ? 'HUMAN_ACTIVE' : 'AI_ACTIVE');
  const isHumanActive = ownershipState === 'HUMAN_ACTIVE' || conversation.ai_enabled === false;
  const assignedAgent = conversation.assigned_agent_name || (isHumanActive ? 'Human Operator' : null);
  const takeoverTime = conversation.takeover_at
    ? new Date(conversation.takeover_at).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
    : null;

  return (
    <div className="h-full max-h-full w-full flex flex-col min-h-0 border border-white/10 rounded-2xl bg-[#0c1326]/85 backdrop-blur-2xl shadow-2xl relative overflow-hidden">
      {/* Specular Rim Light */}
      <div className="absolute inset-x-0 top-0 h-px bg-gradient-to-r from-transparent via-white/25 to-transparent pointer-events-none" />

      {/* Top Header */}
      <div className="p-3 sm:p-4 border-b border-white/10 flex flex-wrap items-center justify-between gap-2 flex-shrink-0 bg-[#090e1d]/70 backdrop-blur-md z-10">
        <div className="flex items-center gap-3">
          <div className="w-8 h-8 sm:w-9 sm:h-9 rounded-xl bg-[var(--color-surface-hover)] border border-[var(--color-border)] flex items-center justify-center font-bold text-xs sm:text-sm text-[var(--color-text-primary)] overflow-hidden relative flex-shrink-0">
            <span className="select-none">
              {conversation.customer_name?.charAt(0)?.toUpperCase() || 'U'}
            </span>
            {customerAvatar && (
              <img
                src={customerAvatar}
                alt={conversation.customer_name || 'Customer'}
                className="absolute inset-0 w-full h-full object-cover"
                onError={(e) => {
                  e.currentTarget.style.display = 'none';
                }}
              />
            )}
          </div>
          <div>
            <div className="flex items-center gap-2">
              <h3 className="font-semibold text-xs sm:text-sm text-[var(--color-text-primary)] truncate max-w-[140px] sm:max-w-[200px]">
                {conversation.customer_name || 'Customer'}
              </h3>
              <span
                data-testid="ownership-badge"
                className={`px-2 py-0.5 rounded-full text-[10px] font-semibold uppercase tracking-wide border ${
                  isHumanActive
                    ? 'bg-amber-500/15 text-amber-300 border-amber-500/30'
                    : 'bg-sky-500/15 text-sky-300 border-sky-500/30'
                }`}
              >
                {isHumanActive ? 'Human Control' : 'AI Active'}
              </span>
            </div>
            <p className="text-[11px] text-[var(--color-text-muted)] capitalize">
              {conversation.channel} Channel
              {isHumanActive && assignedAgent ? ` · Assigned: ${assignedAgent}` : ''}
              {isHumanActive && takeoverTime ? ` · Since ${takeoverTime}` : ''}
            </p>
          </div>
        </div>

        <div className="flex items-center gap-2">
          {isHumanActive ? (
            <Button
              size="sm"
              variant="outline"
              onClick={onReturnToAI}
              disabled={isTakeoverPending || !conversation.profile_id}
              isLoading={isTakeoverPending}
              leftIcon={Bot}
              data-testid="return-to-ai-btn"
            >
              Return to AI
            </Button>
          ) : (
            <Button
              size="sm"
              variant="primary"
              onClick={onTakeover}
              disabled={isTakeoverPending || !conversation.profile_id}
              isLoading={isTakeoverPending}
              leftIcon={UserCheck}
              data-testid="human-takeover-btn"
            >
              Human Takeover
            </Button>
          )}
          <Button
            size="sm"
            variant="outline"
            onClick={onAIReply}
            disabled={isAISending || isHumanActive}
            leftIcon={Sparkles}
          >
            AI Reply
          </Button>
          <Button
            size="sm"
            variant="ghost"
            onClick={onToggleSidebar}
            aria-label="Toggle Details"
          >
            <Info className="w-4 h-4 text-[var(--color-text-muted)]" />
          </Button>
        </div>
      </div>

      {/* Ownership Status Banner */}
      {isHumanActive && (
        <div
          data-testid="takeover-banner"
          className="px-4 py-1.5 bg-amber-500/10 border-b border-amber-500/20 text-[11px] text-amber-200 flex items-center justify-between flex-shrink-0"
        >
          <span>
            AI automation is paused ({ownershipState}). {assignedAgent ? `${assignedAgent} is handling this conversation.` : 'Human operator is in control.'}
          </span>
          <span className="text-amber-300/80 font-mono text-[10px]">
            v{conversation.takeover_version || 1}
          </span>
        </div>
      )}

      {/* Message Feed History - scrollable conversation container */}
      <div
        ref={scrollRef}
        tabIndex={0}
        onWheel={(e) => e.stopPropagation()}
        className="flex-1 min-h-0 overflow-y-auto overscroll-contain p-3 sm:p-4 space-y-2.5 custom-scrollbar focus:outline-none focus:ring-0"
        style={{ scrollBehavior: 'smooth', overscrollBehavior: 'contain', WebkitOverflowScrolling: 'touch' }}
      >
        {isLoading ? (
          <div className="py-12 text-center text-xs text-[var(--color-text-muted)]">
            Loading message log...
          </div>
        ) : (messages || []).length === 0 ? (
          <div className="py-12 text-center text-xs text-[var(--color-text-muted)]">
            No messages exchanged yet.
          </div>
        ) : (
          (messages || []).map((msg, idx) => {
            const isUser = msg.sender === 'user' || msg.direction === 'outbound';
            const isBot = msg.sender === 'bot';

            return (
              <MessageItem
                key={msg.id || idx}
                msg={msg}
                isUser={isUser}
                isBot={isBot}
                customerAvatar={customerAvatar}
                customerName={conversation.customer_name}
              />
            );
          })
        )}
      </div>

      {/* Message Input Bottom Bar - Locked & always visible */}
      <div className="p-2.5 sm:p-3 border-t border-white/10 flex items-center gap-2 flex-shrink-0 bg-[#090e1d]/90 backdrop-blur-md z-10">
        <input
          type="text"
          value={messageInput}
          onChange={(e) => setMessageInput(e.target.value)}
          onKeyDown={handleKeyDown}
          placeholder="Type your message or prompt AI..."
          className="flex-1 px-4 py-2 bg-[var(--color-surface)] border border-[var(--color-border)] rounded-xl text-xs text-[var(--color-text-primary)] placeholder-[var(--color-text-muted)] focus:outline-none focus:ring-2 focus:ring-sky-500/30"
        />
        <Button
          onClick={onSendMessage}
          disabled={!messageInput.trim()}
          variant="primary"
          size="sm"
          aria-label="Send Message"
        >
          <Send className="w-4 h-4" />
        </Button>
      </div>
    </div>
  );
}

MessageFeed.propTypes = {
  conversation: PropTypes.object,
  messages: PropTypes.array,
  isLoading: PropTypes.bool,
  messageInput: PropTypes.string.isRequired,
  setMessageInput: PropTypes.func.isRequired,
  onSendMessage: PropTypes.func.isRequired,
  onAIReply: PropTypes.func.isRequired,
  isAISending: PropTypes.bool,
  onTakeover: PropTypes.func,
  onReturnToAI: PropTypes.func,
  isTakeoverPending: PropTypes.bool,
  onToggleSidebar: PropTypes.func.isRequired,
  t: PropTypes.func.isRequired
};
