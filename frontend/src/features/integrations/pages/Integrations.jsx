import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import {
  ShoppingBag, MessageCircle, Send, Facebook, Instagram,
  MessageSquare, Video, Settings as SettingsIcon, Sparkles, Plug
} from 'lucide-react';
import { toast } from 'sonner';
import api from '@/services/api';
import { capacityText, connectionError, refreshSlots, notifyVerification, usesGateway } from '../slotFeedback';
import { useChannelAccess } from '@/features/integrations/useChannelCapabilities';
import { useProjectStore } from '@/store/projectStore';
import { useTranslation } from '@/lib/translations';
import Button from '@/components/ui/Button';
import { NoProjectState } from '@/components/ui/EmptyState';
import ConnectedIntegrationsList from '../components/ConnectedIntegrationsList';
import IntegrationCard from '../components/IntegrationCard';
import IntegrationConnectModal from '../components/IntegrationConnectModal';
import IntegrationInstructionsDrawer from '../components/IntegrationInstructionsDrawer';
import WhatsAppQRModal from '@/components/WhatsAppQRModal';

export default function Integrations() {
  const { currentProject } = useProjectStore();
  const { channels, capacity, connectable } = useChannelAccess(currentProject?.id);
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const { t } = useTranslation();

  const [selectedProvider, setSelectedProvider] = useState(null);
  const [showModal, setShowModal] = useState(false);
  const [showInstructions, setShowInstructions] = useState(false);
  const [selectedInstructions, setSelectedInstructions] = useState(null);
  const [qrModalOpen, setQrModalOpen] = useState(false);
  const [activeWhatsAppIntegrationId, setActiveWhatsAppIntegrationId] = useState(null);
  const [credentials, setCredentials] = useState({
    apiKey: '',
    shopDomain: '',
    whatsappPhoneNumber: '',
    whatsappBusinessAccountId: '',
    whatsapp_provider: 'baileys',
  });

  const availableIntegrations = [
    { id: 'shopify', name: 'Shopify Store', icon: ShoppingBag, comingSoon: true, description: 'Coming Soon — Shopify channel activation is not yet enabled.', color: 'from-emerald-500 to-green-600' },
    { id: 'whatsapp', name: 'WhatsApp Business', icon: MessageCircle, description: 'Autonomous sales assistant and conversational customer messaging.', color: 'from-green-500 to-emerald-600' },
    { id: 'telegram', name: 'Telegram Bot', icon: Send, comingSoon: true, description: 'Coming Soon — Telegram channel activation is not yet enabled.', color: 'from-sky-500 to-blue-600' },
    { id: 'instagram', name: 'Instagram Direct', icon: Instagram, description: 'Auto-reply to post comments and stories with product checkout links.', color: 'from-pink-500 to-rose-600' },
    { id: 'facebook', name: 'Facebook Messenger', icon: Facebook, description: 'Manage customer conversations from your Facebook Page.', color: 'from-blue-600 to-indigo-700' },
    { id: 'discord', name: 'Discord Community', icon: MessageSquare, comingSoon: true, description: 'Coming Soon — Discord channel activation is not yet available.', color: 'from-indigo-500 to-purple-600' },
    { id: 'tiktok', name: 'TikTok Shop', icon: Video, comingSoon: true, description: 'Coming Soon — TikTok Shop activation is not yet available.', color: 'from-slate-800 to-cyan-700' },
  ];

  const { data: connectedIntegrations } = useQuery({
    queryKey: ['integrations', currentProject?.id],
    queryFn: () => api.integrations.list(currentProject?.id),
    enabled: !!currentProject?.id,
  });

  const connectMutation = useMutation({
    mutationFn: (data) => api.integrations.create(currentProject?.id, data),
    onSuccess: (data) => {
      notifyVerification(toast, t, data);
      refreshSlots(queryClient, currentProject?.id);
      setShowModal(false);
      if (data?.status === 'pending' && usesGateway(data) && data.id) {
        setActiveWhatsAppIntegrationId(data.id);
        setQrModalOpen(true);
      }
      setCredentials({ apiKey: '', shopDomain: '', whatsappPhoneNumber: '', whatsappBusinessAccountId: '', whatsapp_provider: 'baileys' });
    },
    onError: (err) => {
      refreshSlots(queryClient, currentProject?.id);
      toast.error(connectionError(t, err));
    },
  });

  const syncMutation = useMutation({
    mutationFn: (integrationId) => api.integrations.sync(currentProject?.id, integrationId),
    onSuccess: () => toast.success('Sync completed'),
  });

  const verifyMutation = useMutation({
    mutationFn: (integrationId) => api.integrations.verify(currentProject?.id, integrationId),
    onError: (error) => {
      toast.error(connectionError(t, error));
      refreshSlots(queryClient, currentProject?.id);
    },
    onSuccess: (result) => {
      notifyVerification(toast, t, result);
      refreshSlots(queryClient, currentProject?.id);
    },
  });

  const disconnectMutation = useMutation({
    mutationFn: (integrationId) => api.integrations.update(currentProject?.id, integrationId, { status: 'disconnected' }),
    onSuccess: () => {
      toast.success('Integration disconnected');
      refreshSlots(queryClient, currentProject?.id);
    },
  });

  if (!currentProject) {
    return <NoProjectState subtitle={t('integrations.description') || 'Select a project to configure third-party sales and messaging integrations'} />;
  }

  const rawList = Array.isArray(connectedIntegrations) ? connectedIntegrations : (connectedIntegrations?.data || []);
  const getProviderIntegration = (providerId) => {
    const matches = rawList.filter((i) => i.provider === providerId);
    if (!matches.length) return null;
    return matches.find((i) => i.status === 'connected') ||
           matches.find((i) => i.status === 'pending') ||
           matches[0];
  };
  const getStatus = (providerId) => getProviderIntegration(providerId)?.status || 'disconnected';
  const getIntegrationId = (providerId) => getProviderIntegration(providerId)?.id;

  const handleMetaConnect = async () => {
    try {
      const redirectUri = `${window.location.origin}/integrations/meta/callback`;
      const res = await api.integrations.getMetaAuthUrl(currentProject.id, redirectUri);
      if (res.auth_url) window.location.href = res.auth_url;
    } catch {
      toast.error('Failed to initiate Meta authorization');
    }
  };

  const handleConnectSubmit = () => {
    if (!connectable.includes(selectedProvider?.id)) return;
    const configData = { ...credentials, api_key: credentials.apiKey, auto_sync: true };
    if (configData.whatsappPhoneNumber && !configData.phone_number) {
      configData.phone_number = configData.whatsappPhoneNumber;
    }
    connectMutation.mutate({ provider: selectedProvider.id, config: configData });
  };

  return (
    <div className="p-6 max-w-7xl mx-auto space-y-6">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold flex items-center gap-3 text-text-primary tracking-tight">
            <span className="p-2.5 rounded-xl bg-brand-primary/10 border border-brand-primary/20 text-brand-primary">
              <Plug className="w-6 h-6" />
            </span>
            {t('integrations.title')}
          </h1>
          <p className="text-sm text-text-secondary mt-1">{t('integrations.description')}</p>
        </div>
        <div className="flex items-center gap-3">
          <Button disabled={!connectable.some(p => p === 'instagram' || p === 'whatsapp' || p === 'facebook')} onClick={handleMetaConnect} variant="primary" leftIcon={Sparkles}>
            Connect Meta
          </Button>
          <Button onClick={() => navigate('/integrations/manage')} variant="secondary" leftIcon={SettingsIcon}>
            Manage Integrations
          </Button>
        </div>
      </div>

      {capacity && <p role="status" className="text-sm text-text-secondary">{capacityText(t, capacity)}</p>}
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-6">
        {availableIntegrations.map((integration) => {
          const status = getStatus(integration.id);
          const extId = getIntegrationId(integration.id);
          return (
            <IntegrationCard
              key={integration.id}
              integration={{ ...integration, unavailable: !channels.includes(integration.id), admissionBlocked: !connectable.includes(integration.id) }}
              status={status}
              hasIntegration={Boolean(extId)}
              existingIntegrationId={extId}
              onConnect={() => {
                if (integration.comingSoon || !connectable.includes(integration.id)) return;
                setSelectedProvider(integration);
                setShowModal(true);
              }}
              onSync={() => extId && syncMutation.mutate(extId)}
              onVerify={() => {
                if (integration.id === 'whatsapp' && extId) {
                  const waItem = rawList.find((i) => i.id === extId) || getProviderIntegration('whatsapp');
                  const isBaileys = usesGateway(waItem);
                  if (isBaileys && waItem?.id) {
                    setActiveWhatsAppIntegrationId(waItem.id);
                    setQrModalOpen(true);
                    return;
                  }
                }
                if (extId) verifyMutation.mutate(extId);
              }}
              onDelete={() => extId && disconnectMutation.mutate(extId)}
              onOpenInstructions={() => { setSelectedInstructions(integration); setShowInstructions(true); }}
              isConnecting={connectMutation.isPending && selectedProvider?.id === integration.id}
              isSyncing={syncMutation.isPending}
              isVerifying={verifyMutation.isPending}
              isDeleting={disconnectMutation.isPending}
            />
          );
        })}
      </div>

      <ConnectedIntegrationsList
        integrations={connectedIntegrations}
        channels={channels}
        onDelete={(id) => disconnectMutation.mutate(id)}
        onSync={(id) => syncMutation.mutate(id)}
        isDeleting={disconnectMutation.isPending}
        isSyncing={syncMutation.isPending}
        onManage={() => navigate('/integrations/manage')}
      />

      <IntegrationConnectModal
        show={showModal && connectable.includes(selectedProvider?.id)}
        selectedProvider={selectedProvider}
        credentials={credentials}
        setCredentials={setCredentials}
        onClose={() => { setShowModal(false); setSelectedProvider(null); }}
        onSubmit={handleConnectSubmit}
        onMetaConnect={handleMetaConnect}
        isConnecting={connectMutation.isPending}
      />

      <IntegrationInstructionsDrawer
        show={showInstructions}
        integration={selectedInstructions}
        onClose={() => { setShowInstructions(false); setSelectedInstructions(null); }}
      />

      <WhatsAppQRModal
        isOpen={qrModalOpen && channels.includes('whatsapp')}
        onClose={() => setQrModalOpen(false)}
        projectId={currentProject?.id}
        integrationId={activeWhatsAppIntegrationId || getIntegrationId('whatsapp')}
        initialQRCode={getProviderIntegration('whatsapp')?.extra_data?.qr_url}
      />
    </div>
  );
}
