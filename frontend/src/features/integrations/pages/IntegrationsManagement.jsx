import { useState } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { Plus, Edit, Trash2, RefreshCw, Power, Link as LinkIcon, Settings as SettingsIcon } from 'lucide-react';
import { toast } from 'sonner';
import GlassCard from '@/components/ui/GlassCard';
import Button from '@/components/ui/Button';
import Badge from '@/components/ui/Badge';
import { NoProjectState, EmptyState } from '@/components/ui/EmptyState';
import SkeletonLoader from '@/components/ui/SkeletonLoader';
import api from '@/services/api';
import WhatsAppQRModal from '@/components/WhatsAppQRModal';
import { capacityText, connectionError, refreshSlots, notifyVerification, usesGateway } from '../slotFeedback';
import { useChannelAccess } from '@/features/integrations/useChannelCapabilities';
import { useProjectStore } from '@/store/projectStore';
import { useTranslation } from '@/lib/translations';
import IntegrationManageModal from '../components/IntegrationManageModal';

export default function IntegrationsManagement() {
  const { currentProject } = useProjectStore();
  const { t } = useTranslation();
  const { channels, capacity, connectable } = useChannelAccess(currentProject?.id);
  const queryClient = useQueryClient();

  const [qrTarget, setQrTarget] = useState(null);
  const [showModal, setShowModal] = useState(false);
  const [editingIntegration, setEditingIntegration] = useState(null);
  const [formData, setFormData] = useState({
    provider: '',
    name: '',
    apiKey: '',
    apiSecret: '',
    webhookUrl: '',
    config: {},
  });

  const { data: integrationsData, isLoading } = useQuery({
    queryKey: ['integrations', currentProject?.id],
    queryFn: () => api.integrations.list(currentProject?.id),
    enabled: !!currentProject?.id,
  });

  const rawList = integrationsData?.data || (Array.isArray(integrationsData) ? integrationsData : []);

  const createMutation = useMutation({
    mutationFn: (data) => api.integrations.create(currentProject?.id, data),
    onSuccess: (result) => {
      notifyVerification(toast, t, result);
      if (result?.status === 'pending' && usesGateway(result) && result.id) {
        setQrTarget({ project: currentProject.id, id: result.id });
      }
      refreshSlots(queryClient, currentProject?.id);
      resetForm();
    },
    onError: (err) => {
      refreshSlots(queryClient, currentProject?.id);
      toast.error(connectionError(t, err));
    },
  });

  const updateMutation = useMutation({
    mutationFn: ({ id, data }) => api.integrations.update(currentProject?.id, id, data),
    onSuccess: () => {
      toast.success('Integration updated');
      refreshSlots(queryClient, currentProject?.id);
      resetForm();
    },
    onError: (err) => toast.error(err.response?.data?.detail || 'Failed to update'),
  });

  const deleteMutation = useMutation({
    mutationFn: (id) => api.integrations.delete(currentProject?.id, id),
    onSuccess: () => {
      toast.success('Integration deleted');
      refreshSlots(queryClient, currentProject?.id);
    },
  });

  const syncMutation = useMutation({
    mutationFn: (id) => api.integrations.sync(currentProject?.id, id),
    onSuccess: () => toast.success('Sync started'),
  });

  const testMutation = useMutation({
    mutationFn: (id) => api.integrations.verify(currentProject?.id, id),
    onSuccess: (result) => notifyVerification(toast, t, result),
    onError: (err) => toast.error(connectionError(t, err)),
    onSettled: () => refreshSlots(queryClient, currentProject?.id),
  });

  const resetForm = () => {
    setFormData({ provider: '', name: '', apiKey: '', apiSecret: '', webhookUrl: '', config: {} });
    setShowModal(false);
    setEditingIntegration(null);
  };

  const handleEdit = (integration) => {
    setEditingIntegration(integration);
    setFormData({
      provider: integration.provider,
      name: integration.name || '',
      apiKey: '••••••••',
      apiSecret: '••••••••',
      webhookUrl: integration.webhook_url || '',
      config: integration.config || {},
    });
    setShowModal(true);
  };

  const handleSubmit = (e) => {
    e.preventDefault();
    if (!(editingIntegration ? channels : connectable).includes(formData.provider)) return;
    const payload = {
      provider: formData.provider,
      name: formData.name || formData.provider,
      credentials: {
        api_key: formData.apiKey,
        api_secret: formData.apiSecret,
        webhook_url: formData.webhookUrl,
      },
      config: { ...formData.config, ...(!editingIntegration && formData.apiKey ? { api_key: formData.apiKey } : {}) },
    };

    if (editingIntegration) {
      updateMutation.mutate({ id: editingIntegration.id, data: payload });
    } else {
      createMutation.mutate(payload);
    }
  };

  if (!currentProject) {
    return <NoProjectState subtitle="Select a project to manage platform API credentials and webhook endpoints" />;
  }

  return (
    <div className="p-6 max-w-7xl mx-auto space-y-6">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold flex items-center gap-3 text-text-primary tracking-tight">
            <span className="p-2.5 rounded-xl bg-brand-primary/10 border border-brand-primary/20 text-brand-primary">
              <SettingsIcon className="w-6 h-6" />
            </span>
            Integrations Manager
          </h1>
          <p className="text-sm text-text-secondary mt-1">Direct credential tokens and webhook configuration</p>
        </div>
        <Button disabled={!connectable.length} onClick={() => setShowModal(true)} variant="primary" leftIcon={Plus}>
          Add Integration
        </Button>
      </div>

      {capacity && <p role="status" className="text-sm text-text-secondary">{capacityText(t, capacity)}</p>}
      {isLoading ? (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          {Array.from({ length: 4 }).map((_, i) => (
            <SkeletonLoader key={i} type="card" />
          ))}
        </div>
      ) : rawList.length === 0 ? (
        <EmptyState
          icon={LinkIcon}
          title="No Integrations Configured"
          description={channels.length ? 'Connect a channel to get started.' : t('integrations.unavailable')}
          actionLabel={connectable.length ? 'Add Integration' : undefined}
          onAction={() => setShowModal(true)}
        />
      ) : (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          {rawList.map((item) => (
            <GlassCard key={item.id} className="p-5 border border-border rounded-2xl flex flex-col justify-between">
              <div>
                <div className="flex items-center justify-between mb-3">
                  <div>
                    <h3 className="font-bold text-text-primary text-base">{item.name || item.provider}</h3>
                    <span className="text-xs font-mono uppercase text-text-muted">{item.provider}</span>
                  </div>
                  <Badge variant={channels.includes(item.provider) && item.status === 'connected' ? 'success' : 'default'} withDot>
                    {channels.includes(item.provider) || item.status === 'disconnected'
                      ? item.status : t('integrations.unavailable')}
                  </Badge>
                </div>

                {item.webhook_url && (
                  <p className="text-xs font-mono text-text-muted truncate mb-3 p-2 rounded-lg bg-surface-subtle">
                    {item.webhook_url}
                  </p>
                )}
              </div>

              <div className="flex items-center gap-2 pt-3 border-t border-border">
                <Button disabled={!channels.includes(item.provider)} onClick={() => syncMutation.mutate(item.id)} variant="secondary" size="sm" className="flex-1" leftIcon={RefreshCw}>
                  Sync
                </Button>
                <Button disabled={!channels.includes(item.provider)} onClick={() => usesGateway(item) ? setQrTarget({ project: currentProject.id, id: item.id }) : testMutation.mutate(item.id)} variant="secondary" size="sm" className="flex-1" leftIcon={Power}>
                  Test
                </Button>
                <Button disabled={!channels.includes(item.provider)} onClick={() => handleEdit(item)} variant="outline" size="sm" className="px-3" title="Edit">
                  <Edit className="w-4 h-4" />
                </Button>
                {!channels.includes(item.provider) && (
                  <Button
                    disabled={item.status === 'disconnected' || updateMutation.isPending}
                    onClick={() => updateMutation.mutate({ id: item.id, data: { status: 'disconnected' } })}
                    variant="outline"
                    size="sm"
                  >
                    Disconnect
                  </Button>
                )}
                <Button
                  onClick={() => {
                    if (window.confirm('Delete this integration?')) deleteMutation.mutate(item.id);
                  }}
                  variant="danger"
                  size="sm"
                  className="px-3"
                  title="Delete"
                >
                  <Trash2 className="w-4 h-4" />
                </Button>
              </div>
            </GlassCard>
          ))}
        </div>
      )}

      {qrTarget?.project === currentProject.id && channels.includes('whatsapp') && (
        <WhatsAppQRModal
          isOpen
          projectId={currentProject.id}
          integrationId={qrTarget.id}
          onClose={() => setQrTarget(null)}
        />
      )}
      <IntegrationManageModal
        channels={editingIntegration ? channels : connectable}
        show={showModal && (!editingIntegration || channels.includes(formData.provider))}
        isEditing={Boolean(editingIntegration)}
        formData={formData}
        setFormData={setFormData}
        onClose={resetForm}
        onSubmit={handleSubmit}
      />
    </div>
  );
}
