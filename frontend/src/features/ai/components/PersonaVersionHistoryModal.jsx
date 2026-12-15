import React, { useState, useEffect } from 'react';
import { motion, AnimatePresence } from 'framer-motion';
import { History, RotateCcw, X, CheckCircle, Calendar, ShieldCheck } from 'lucide-react';
import Button from '@/components/ui/Button';
import api from '@/services/api';
import { toast } from 'sonner';

export default function PersonaVersionHistoryModal({ isOpen, onClose, projectId, onRollbackSuccess }) {
  const [versions, setVersions] = useState([]);
  const [isLoading, setIsLoading] = useState(false);
  const [rollingBackVer, setRollingBackVer] = useState(null);

  useEffect(() => {
    if (isOpen && projectId) {
      loadVersions();
    }
  }, [isOpen, projectId]);

  const loadVersions = async () => {
    try {
      setIsLoading(true);
      const data = await api.persona.listVersions(projectId);
      setVersions(data || []);
    } catch (err) {
      console.error('Failed to load persona versions:', err);
      toast.error('تعذر تحميل سجل الإصدارات.');
    } finally {
      setIsLoading(false);
    }
  };

  const handleRollback = async (versionNumber) => {
    try {
      setRollingBackVer(versionNumber);
      await api.persona.rollback(projectId, versionNumber);
      toast.success(`تم استعادة الإصدار رقم ${versionNumber} بنجاح!`);
      onRollbackSuccess?.();
      onClose();
    } catch (err) {
      console.error('Rollback failed:', err);
      toast.error(err.response?.data?.detail || 'فشل في استعادة الإصدار.');
    } finally {
      setRollingBackVer(null);
    }
  };

  if (!isOpen) return null;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/60 backdrop-blur-sm">
      <motion.div
        initial={{ opacity: 0, scale: 0.95 }}
        animate={{ opacity: 1, scale: 1 }}
        exit={{ opacity: 0, scale: 0.95 }}
        className="w-full max-w-2xl bg-slate-900 border border-white/10 rounded-2xl overflow-hidden shadow-2xl flex flex-col max-h-[85vh]"
      >
        {/* Header */}
        <div className="p-5 border-b border-white/10 flex items-center justify-between">
          <div className="flex items-center gap-3">
            <span className="p-2.5 rounded-xl bg-accent-primary/10 text-accent-primary border border-accent-primary/20">
              <History className="w-5 h-5" />
            </span>
            <div>
              <h3 className="font-bold text-white text-lg">سجل إصدارات الشخصية (Version History)</h3>
              <p className="text-xs text-slate-400">إصدارات غير قابلة للتعديل مع إمكانية الاستعادة الفورية</p>
            </div>
          </div>
          <button onClick={onClose} className="p-1.5 rounded-lg text-slate-400 hover:text-white hover:bg-white/5 transition">
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Content */}
        <div className="p-5 overflow-y-auto space-y-3 flex-1">
          {isLoading ? (
            <div className="text-center py-8 text-slate-400 text-sm">جاري تحميل الإصدارات...</div>
          ) : versions.length === 0 ? (
            <div className="text-center py-8 text-slate-400 text-sm">لا توجد إصدارات سابقة مسجلة بعد.</div>
          ) : (
            versions.map((ver) => {
              const snapshot = ver.snapshot || {};
              const dateStr = new Date(ver.created_at).toLocaleString('ar-EG');
              return (
                <div
                  key={ver.id}
                  className="p-4 rounded-xl bg-white/5 border border-white/10 hover:border-white/20 transition flex items-center justify-between gap-4"
                >
                  <div className="space-y-1">
                    <div className="flex items-center gap-2">
                      <span className="px-2.5 py-0.5 rounded-full text-xs font-bold bg-accent-primary/20 text-accent-primary border border-accent-primary/30">
                        الإصدار v{ver.version_number}
                      </span>
                      <span className="text-sm font-semibold text-white">
                        {snapshot.name || 'Alex'} ({snapshot.preferred_dialect || 'egyptian_arabic'})
                      </span>
                    </div>
                    <p className="text-xs text-slate-300">{ver.change_summary || 'تعديل على إعدادات الشخصية'}</p>
                    <div className="flex items-center gap-2 text-[11px] text-slate-400">
                      <Calendar className="w-3.5 h-3.5" />
                      <span>{dateStr}</span>
                    </div>
                  </div>

                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => handleRollback(ver.version_number)}
                    disabled={rollingBackVer === ver.version_number}
                    className="flex items-center gap-1.5 whitespace-nowrap text-xs"
                  >
                    <RotateCcw className="w-3.5 h-3.5" />
                    {rollingBackVer === ver.version_number ? 'جاري الاستعادة...' : 'استعادة (Rollback)'}
                  </Button>
                </div>
              );
            })
          )}
        </div>

        {/* Footer */}
        <div className="p-4 border-t border-white/10 bg-slate-900/80 flex justify-end">
          <Button variant="ghost" onClick={onClose}>
            إغلاق
          </Button>
        </div>
      </motion.div>
    </div>
  );
}
