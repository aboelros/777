const reasons = new Set([
  'integration_limit_reached', 'subscription_required', 'trial_expired',
  'integration_verification_superseded', 'integration_record_conflict', 'integration_disabled', 'integration_admission_unavailable',
]);

export function connectionError(t, error) {
  const code = error?.response?.data?.detail ?? error?.message;
  return t('integrations.' + (reasons.has(code) ? code : 'connection_failed'));
}

export function capacityText(t, capacity) {
  if (!capacity) return '';
  const count = capacity.reason === 'subscription_required' ? ''
    : t('integrations.slots') + ' ' + capacity.used + ' / ' + capacity.limit;
  return [count, capacity.reason && connectionError(t, {message: capacity.reason})].filter(Boolean).join(' · ');
}

export function refreshSlots(client, project) {
  for (const key of ['channel-capabilities', 'integrations']) {
    client.invalidateQueries({ queryKey: [key, project] });
  }
}

export function usesGateway(record) {
  if (record?.provider !== 'whatsapp') return false;
  const kind = record.config?.whatsapp_provider || record.extra_data?.provider;
  return ['baileys', 'wa_gateway', 'go_whatsapp'].includes(kind)
    || (!kind && record.extra_data?.setup_method === 'qr_code');
}

export function notifyVerification(toast, t, result) {
  // Creation returns a resource. Manual verification returns an outcome and resource status.
  const state = result?.integration_status ?? result?.status;
  if (result?.status === 'error' || state === 'error') {
    toast.error(t('integrations.verification_failed'));
  } else if (state === 'pending') {
    toast.info(t(usesGateway(result) ? 'integrations.verification_qr' : 'integrations.verification_pending'));
  } else if (state === 'disconnected') {
    toast.info(t('integrations.verification_disconnected'));
  } else if (state === 'connected' && ['success', 'connected'].includes(result?.status)) {
    toast.success(t('integrations.connect_success'));
  } else {
    toast.error(t('integrations.verification_failed'));
  }
}
