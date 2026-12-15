import React, { useState } from 'react';
import { motion, AnimatePresence } from 'framer-motion';
import { Sparkles, Send, X, Bot, Clock, Languages, Gauge } from 'lucide-react';
import Button from '@/components/ui/Button';
import Input from '@/components/ui/Input';
import api from '@/services/api';
import { toast } from 'sonner';

export default function PersonaPreviewDrawer({ isOpen, onClose, projectId, currentConfig }) {
  const [messages, setMessages] = useState([
    {
      sender: 'bot',
      text: 'أهلاً بحضرتك! أنا المساعد الذكي لمتجرك. تحب تسأل عن أي منتج أو استفسار؟',
      metrics: null,
    },
  ]);
  const [inputMessage, setInputMessage] = useState('');
  const [isSimulating, setIsSimulating] = useState(false);

  const handleSend = async (e) => {
    e?.preventDefault();
    const text = inputMessage.trim();
    if (!text || isSimulating) return;

    const userMsg = { sender: 'user', text };
    setMessages((prev) => [...prev, userMsg]);
    setInputMessage('');
    setIsSimulating(true);

    try {
      const res = await api.persona.preview(projectId, {
        message: text,
        dialect: currentConfig.preferred_dialect,
        formality_level: currentConfig.formality_level,
        personality_traits: currentConfig.personality_traits,
        sales_objectives: currentConfig.sales_objectives,
      });

      setMessages((prev) => [
        ...prev,
        {
          sender: 'bot',
          text: res.reply,
          metrics: {
            dialect: res.dialect_used,
            latency: res.latency_ms,
            traits: res.traits_applied,
          },
        },
      ]);
    } catch (err) {
      console.error('Simulation preview failed:', err);
      toast.error('فشل في محاكاة الرد. يرجى التأكد من تشغيل الخادم.');
      setMessages((prev) => [
        ...prev,
        {
          sender: 'bot',
          text: 'عذراً، حدث خطأ أثناء المحاكاة. يرجى المحاولة مرة ثانية.',
          metrics: null,
        },
      ]);
    } finally {
      setIsSimulating(false);
    }
  };

  if (!isOpen) return null;

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-black/60 backdrop-blur-sm">
      <motion.div
        initial={{ x: '100%' }}
        animate={{ x: 0 }}
        exit={{ x: '100%' }}
        transition={{ type: 'spring', damping: 25, stiffness: 200 }}
        className="w-full max-w-lg bg-slate-900 border-l border-white/10 h-full flex flex-col shadow-2xl"
      >
        {/* Header */}
        <div className="p-4 border-b border-white/10 flex items-center justify-between bg-slate-900/80">
          <div className="flex items-center gap-2">
            <span className="p-2 rounded-lg bg-emerald-500/10 text-emerald-400 border border-emerald-500/20">
              <Bot className="w-5 h-5" />
            </span>
            <div>
              <h3 className="font-bold text-white text-base">محاكي الشخصية التفاعلي (Live Simulator)</h3>
              <p className="text-xs text-slate-400">تجربة فورية للهجة والسمات المحددة</p>
            </div>
          </div>
          <button
            onClick={onClose}
            className="p-1.5 rounded-lg text-slate-400 hover:text-white hover:bg-white/5 transition"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Configuration Pill */}
        <div className="px-4 py-2 bg-slate-800/40 border-b border-white/5 flex flex-wrap gap-2 text-xs text-slate-300">
          <span className="flex items-center gap-1 bg-white/5 px-2 py-1 rounded">
            <Languages className="w-3.5 h-3.5 text-accent-primary" />
            {currentConfig?.preferred_dialect || 'egyptian_arabic'}
          </span>
          <span className="flex items-center gap-1 bg-white/5 px-2 py-1 rounded">
            <Gauge className="w-3.5 h-3.5 text-emerald-400" />
            رسمية: {currentConfig?.formality_level || 3}/5
          </span>
        </div>

        {/* Messages Feed */}
        <div className="flex-1 overflow-y-auto p-4 space-y-3">
          {messages.map((msg, idx) => (
            <div
              key={idx}
              className={`flex flex-col ${msg.sender === 'user' ? 'items-end' : 'items-start'}`}
            >
              <div
                className={`max-w-[85%] rounded-2xl p-3 text-sm ${
                  msg.sender === 'user'
                    ? 'bg-accent-primary text-white rounded-tr-none'
                    : 'bg-white/10 text-slate-100 rounded-tl-none border border-white/10'
                }`}
              >
                <p className="whitespace-pre-wrap leading-relaxed">{msg.text}</p>
              </div>

              {msg.metrics && (
                <div className="flex items-center gap-2 text-[10px] text-slate-400 mt-1 px-1">
                  <span className="flex items-center gap-0.5">
                    <Clock className="w-3 h-3" />
                    {msg.metrics.latency} ms
                  </span>
                  <span>•</span>
                  <span>اللهجة: {msg.metrics.dialect}</span>
                </div>
              )}
            </div>
          ))}

          {isSimulating && (
            <div className="flex items-center gap-2 text-xs text-slate-400 p-2 bg-white/5 rounded-xl w-fit">
              <Sparkles className="w-4 h-4 animate-spin text-accent-primary" />
              جاري توليد الرد بالشخصية المحددة...
            </div>
          )}
        </div>

        {/* Input Bar */}
        <form onSubmit={handleSend} className="p-4 border-t border-white/10 bg-slate-900/90 flex gap-2">
          <input
            type="text"
            value={inputMessage}
            onChange={(e) => setInputMessage(e.target.value)}
            placeholder="اكتب استفسار عميل (مثال: الشحن بكام؟)..."
            className="flex-1 bg-white/5 border border-white/10 rounded-xl px-4 py-2.5 text-sm text-white focus:outline-none focus:border-accent-primary"
            disabled={isSimulating}
          />
          <Button type="submit" disabled={isSimulating || !inputMessage.trim()} className="px-4">
            <Send className="w-4 h-4" />
          </Button>
        </form>
      </motion.div>
    </div>
  );
}
