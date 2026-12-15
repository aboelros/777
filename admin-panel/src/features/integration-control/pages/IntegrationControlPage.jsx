/**
 * Admin Panel -> Integration Control Center
 * Authoritative UI for global, per-account, and bulk integration availability + audit history.
 */

import React, { useEffect, useState, useCallback } from 'react';
import { adminApi } from '@/lib/api';

export default function IntegrationControlPage() {
  const [providers, setProviders] = useState([]);
  const [auditLogs, setAuditLogs] = useState([]);
  const [accounts, setAccounts] = useState([]);
  const [searchQuery, setSearchQuery] = useState('');
  const [selectedAccount, setSelectedAccount] = useState(null);
  const [selectedBulkIds, setSelectedBulkIds] = useState([]);
  const [bulkProvider, setBulkProvider] = useState('whatsapp');
  const [confirmModal, setConfirmModal] = useState(null);
  const [reasonText, setReasonText] = useState('');
  const [error, setError] = useState('');

  const loadOverview = useCallback(async () => {
    try {
      const { data } = await adminApi.getIntegrationOverview();
      setProviders(data.providers || []);
      setAuditLogs(data.audit_logs || []);
    } catch (err) {
      setError(err.response?.data?.detail || 'Failed to load integration overview');
    }
  }, []);

  const searchAccounts = useCallback(async (q = '') => {
    try {
      const { data } = await adminApi.searchIntegrationAccounts(q, 1);
      setAccounts(data.accounts || []);
    } catch (err) {
      setError(err.response?.data?.detail || 'Failed to search accounts');
    }
  }, []);

  useEffect(() => {
    loadOverview();
    searchAccounts('');
  }, [loadOverview, searchAccounts]);

  const openAccountMatrix = async (projectId) => {
    try {
      const { data } = await adminApi.getAccountIntegrations(projectId);
      setSelectedAccount(data);
    } catch (err) {
      setError(err.response?.data?.detail || 'Failed to load account integration matrix');
    }
  };

  const handleConfirmSubmit = async () => {
    if (!confirmModal) return;
    try {
      if (confirmModal.type === 'global') {
        await adminApi.setGlobalIntegration(confirmModal.provider, {
          is_enabled: confirmModal.nextEnabled,
          reason: reasonText || 'Admin global toggle',
          confirm: true,
        });
      } else if (confirmModal.type === 'bulk') {
        await adminApi.bulkSetAccountIntegration({
          provider: confirmModal.provider,
          is_enabled: confirmModal.nextEnabled,
          project_ids: selectedBulkIds,
          reason: reasonText || 'Admin bulk operation',
          confirm: true,
        });
      }
      setConfirmModal(null);
      setReasonText('');
      await loadOverview();
      if (selectedAccount) await openAccountMatrix(selectedAccount.project_id);
    } catch (err) {
      setError(err.response?.data?.detail || 'Operation failed');
    }
  };

  const toggleAccountProvider = async (projectId, provider, nextEnabled) => {
    try {
      await adminApi.setAccountIntegration(projectId, provider, {
        is_enabled: nextEnabled,
        reason: 'Admin per-account update',
      });
      await openAccountMatrix(projectId);
      await loadOverview();
    } catch (err) {
      setError(err.response?.data?.detail || 'Failed updating account policy');
    }
  };

  const toggleBulkSelect = (pid) => {
    setSelectedBulkIds((prev) => (prev.includes(pid) ? prev.filter((id) => id !== pid) : [...prev, pid]));
  };

  return (
    <div style={{ padding: '1.5rem', display: 'flex', flexDirection: 'column', gap: '1.5rem' }}>
      <div>
        <h1 style={{ fontSize: '1.5rem', fontWeight: 700 }}>Integration Control Center</h1>
        <p style={{ color: 'var(--text-muted)' }}>
          Manage global and per-account integration availability independently of connection status.
        </p>
      </div>

      {error && (
        <div style={{ padding: '0.75rem', borderRadius: '8px', background: 'rgba(239,68,68,0.15)', color: '#f87171' }}>
          {String(error)}
        </div>
      )}

      {/* A. Global Integration Controls */}
      <section style={{ background: 'var(--bg-surface)', padding: '1.25rem', borderRadius: '12px', border: '1px solid var(--border)' }}>
        <h2 style={{ fontSize: '1.125rem', fontWeight: 600, marginBottom: '1rem' }}>Global Platform Controls</h2>
        <table style={{ width: '100%', borderCollapse: 'collapse', textAlign: 'left' }}>
          <thead>
            <tr style={{ borderBottom: '1px solid var(--border)' }}>
              <th>Integration</th><th>Global Status</th><th>Enabled Accounts</th><th>Active Connections</th><th>Last Updated</th><th>Admin</th><th>Action</th>
            </tr>
          </thead>
          <tbody>
            {providers.map((p) => (
              <tr key={p.provider} style={{ borderBottom: '1px solid var(--border)' }}>
                <td style={{ padding: '0.6rem 0' }}>{p.label}</td>
                <td>{!p.release_allowed ? 'UNAVAILABLE' : p.is_enabled ? 'ENABLED' : 'DISABLED'}</td>
                <td>{p.enabled_accounts} / {p.total_accounts}</td>
                <td>{p.active_connections}</td>
                <td>{p.updated_at ? new Date(p.updated_at).toLocaleString() : '-'}</td>
                <td>{p.updated_by}</td>
                <td>
                  <button
                    disabled={!p.release_allowed && !p.is_enabled}
                    onClick={() => setConfirmModal({ type: 'global', provider: p.provider, nextEnabled: !p.is_enabled })}
                    style={{ padding: '0.35rem 0.75rem', borderRadius: '6px', cursor: 'pointer' }}
                  >
                    {p.is_enabled ? 'Disable Globally' : 'Enable Globally'}
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>

      {/* B & C. Account-Level & Bulk Controls */}
      <section style={{ background: 'var(--bg-surface)', padding: '1.25rem', borderRadius: '12px', border: '1px solid var(--border)' }}>
        <h2 style={{ fontSize: '1.125rem', fontWeight: 600, marginBottom: '0.75rem' }}>Merchant Account & Bulk Controls</h2>
        <div style={{ display: 'flex', gap: '0.75rem', flexWrap: 'wrap', marginBottom: '1rem' }}>
          <input
            type="text"
            placeholder="Search account name or code..."
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            style={{ padding: '0.5rem', borderRadius: '6px', minWidth: '240px' }}
          />
          <button onClick={() => searchAccounts(searchQuery)}>Search</button>
          <select value={bulkProvider} onChange={(e) => setBulkProvider(e.target.value)}>
            {providers.map((p) => (
              <option key={p.provider} value={p.provider}>{p.label}</option>
            ))}
          </select>
          <button
            disabled={!selectedBulkIds.length || !providers.some(p => p.provider === bulkProvider && p.release_allowed)}
            onClick={() => setConfirmModal({ type: 'bulk', provider: bulkProvider, nextEnabled: true })}
          >
            Bulk Enable ({selectedBulkIds.length})
          </button>
          <button
            disabled={selectedBulkIds.length === 0}
            onClick={() => setConfirmModal({ type: 'bulk', provider: bulkProvider, nextEnabled: false })}
          >
            Bulk Disable ({selectedBulkIds.length})
          </button>
        </div>

        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1.5fr', gap: '1rem' }}>
          <div>
            {accounts.map((a) => (
              <div key={a.project_id} style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', padding: '0.45rem', borderBottom: '1px solid var(--border)' }}>
                <label style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
                  <input type="checkbox" checked={selectedBulkIds.includes(a.project_id)} onChange={() => toggleBulkSelect(a.project_id)} />
                  <span>{a.name} ({a.project_code})</span>
                </label>
                <button onClick={() => openAccountMatrix(a.project_id)}>Manage</button>
              </div>
            ))}
          </div>

          <div>
            {selectedAccount ? (
              <div>
                <h3 style={{ fontWeight: 600, marginBottom: '0.5rem' }}>Account: {selectedAccount.project_name}</h3>
                <table style={{ width: '100%', borderCollapse: 'collapse', textAlign: 'left' }}>
                  <thead>
                    <tr style={{ borderBottom: '1px solid var(--border)' }}>
                      <th>Provider</th><th>Effective</th><th>Block Reason</th><th>Connection</th><th>Account Toggle</th>
                    </tr>
                  </thead>
                  <tbody>
                    {selectedAccount.providers.map((row) => (
                      <tr key={row.provider} style={{ borderBottom: '1px solid var(--border)' }}>
                        <td style={{ padding: '0.45rem 0' }}>{row.label}</td>
                        <td>{row.effective_enabled ? 'ENABLED' : 'BLOCKED'}</td>
                        <td>{row.blocked_by || 'none'}</td>
                        <td>{row.connection_status}</td>
                        <td>
                          <button disabled={!row.release_allowed && !row.account_enabled} onClick={() => toggleAccountProvider(selectedAccount.project_id, row.provider, !row.account_enabled)}>
                            {row.account_enabled ? 'Disable' : 'Enable'}
                          </button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <p style={{ color: 'var(--text-muted)' }}>Select a merchant account to inspect or toggle integrations.</p>
            )}
          </div>
        </div>
      </section>

      {/* Audit History */}
      <section style={{ background: 'var(--bg-surface)', padding: '1.25rem', borderRadius: '12px', border: '1px solid var(--border)' }}>
        <h2 style={{ fontSize: '1.125rem', fontWeight: 600, marginBottom: '0.75rem' }}>Recent Policy Audit Trail</h2>
        {auditLogs.slice(0, 10).map((log) => (
          <div key={log.id} style={{ fontSize: '0.875rem', padding: '0.35rem 0', borderBottom: '1px solid var(--border)' }}>
            [{log.created_at}] <strong>{log.admin_actor}</strong> set <strong>{log.provider}</strong> ({log.scope}
            {log.project_id ? `:${log.project_id}` : ''}) -&gt; <strong>{String(log.new_enabled)}</strong> ({log.reason || 'no note'})
          </div>
        ))}
      </section>

      {/* Confirmation Modal */}
      {confirmModal && (
        <div style={{ position: 'fixed', inset: 0, background: 'rgba(0,0,0,0.65)', display: 'flex', alignItems: 'center', justifyContent: 'center', zIndex: 100 }}>
          <div style={{ background: 'var(--bg-surface)', padding: '1.5rem', borderRadius: '12px', width: '400px', border: '1px solid var(--border)' }}>
            <h3 style={{ fontWeight: 700, marginBottom: '0.5rem' }}>Confirm {confirmModal.type.toUpperCase()} Change</h3>
            <p style={{ marginBottom: '0.75rem' }}>
              {confirmModal.nextEnabled ? 'Enable' : 'Disable'} <strong>{confirmModal.provider}</strong>{' '}
              {confirmModal.type === 'bulk' ? `for ${selectedBulkIds.length} selected accounts` : 'globally across the platform'}?
            </p>
            <input
              type="text"
              placeholder="Reason / change note (optional)"
              value={reasonText}
              onChange={(e) => setReasonText(e.target.value)}
              style={{ width: '100%', padding: '0.5rem', marginBottom: '1rem' }}
            />
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '0.5rem' }}>
              <button onClick={() => setConfirmModal(null)}>Cancel</button>
              <button onClick={handleConfirmSubmit}>Confirm</button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
