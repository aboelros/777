import { useQuery } from '@tanstack/react-query';
import api from '@/services/api';

const empty = [];

export function useChannelAccess(projectId) {
  const { data, isError, isPlaceholderData, isLoading } = useQuery({
    queryKey: ['channel-capabilities', projectId],
    queryFn: () => api.integrations.capabilities(projectId),
    enabled: Boolean(projectId),
    refetchInterval: 60000,
  });
  const channels = projectId && !isError && !isPlaceholderData && Array.isArray(data?.channels)
    ? data.channels : empty;
  const capacity = channels.length ? data.integration_capacity : null;
  const connectable = channels.filter(p => Array.isArray(data.connectable) && data.connectable.includes(p));
  return { channels, connectable, capacity, loading: Boolean(projectId && (isLoading || isPlaceholderData)) };
}

export default function useChannelCapabilities(projectId) {
  return useChannelAccess(projectId).channels;
}
