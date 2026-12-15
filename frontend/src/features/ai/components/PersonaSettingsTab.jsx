import React from 'react';
import { motion } from 'framer-motion';
import { useProjectStore } from '../../../store/projectStore';
import PersonaStudio from './PersonaStudio';

export default function PersonaSettingsTab() {
  const { currentProject } = useProjectStore();

  if (!currentProject) {
    return (
      <div className="p-8 text-center text-slate-400">
        يرجى اختيار مشروع لتعديل شخصية الذكاء الاصطناعي وهويتها.
      </div>
    );
  }

  return (
    <motion.div
      initial={{ opacity: 0, y: 10 }}
      animate={{ opacity: 1, y: 0 }}
      className="space-y-6"
    >
      <PersonaStudio project={currentProject} />
    </motion.div>
  );
}
