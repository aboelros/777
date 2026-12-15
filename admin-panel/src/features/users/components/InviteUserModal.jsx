import { useState } from 'react';
import Button from '@/components/ui/Button';
import Input from '@/components/ui/Input';

export default function InviteUserModal({ isOpen, onClose, onInvite, invitations = [], onResend, onRevoke }) {
  const [email, setEmail] = useState('');
  const [name, setName] = useState('');
  const [role, setRole] = useState('user');
  const [deliveryMode, setDeliveryMode] = useState('email');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');
  const [createdManual, setCreatedManual] = useState(null);
  const [copied, setCopied] = useState(false);
  const [invSearch, setInvSearch] = useState('');
  const [invStatus, setInvStatus] = useState('all');
  const [actionBusyId, setActionBusyId] = useState(null);

  if (!isOpen) return null;

  const handleClose = () => {
    setCreatedManual(null);
    setCopied(false);
    setError('');
    onClose();
  };

  const handleCopy = async () => {
    if (!createdManual?.accept_url) return;
    try {
      await navigator.clipboard.writeText(createdManual.accept_url);
      setCopied(true);
    } catch {
      setError('Clipboard copy failed; copy the link manually.');
    }
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError('');
    setSubmitting(true);
    try {
      const result = await onInvite({ email: email.trim(), name: name.trim() || null, role, delivery_mode: deliveryMode });
      setEmail('');
      setName('');
      setRole('user');
      if (deliveryMode === 'manual' && result?.accept_url) {
        setCreatedManual(result);
      } else {
        handleClose();
      }
    } catch (err) {
      setError(err?.response?.data?.detail || err?.message || 'Failed to send invitation');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div style={{ position: 'fixed', inset: 0, background: 'rgba(0,0,0,0.65)', display: 'grid', placeItems: 'center', zIndex: 50, padding: '1rem' }}>
      <div style={{ width: '100%', maxWidth: '520px', maxHeight: '90vh', overflowY: 'auto', background: 'var(--bg-elevated, #0f172a)', border: '1px solid var(--border-color, rgba(255,255,255,0.12))', borderRadius: '14px', padding: '1.5rem' }}>
        <h2 style={{ fontSize: '1.15rem', fontWeight: 700, marginBottom: '0.5rem' }}>Invite User</h2>
        <p style={{ fontSize: '0.85rem', color: 'var(--text-secondary)', marginBottom: '1rem' }}>
          Issues a single-use 24-hour invitation. Manual links must be delivered privately and leave the account restricted until email ownership is verified.
        </p>

        {error && (
          <div style={{ padding: '0.65rem', marginBottom: '0.75rem', background: 'rgba(239,68,68,0.12)', color: '#fca5a5', borderRadius: '8px', fontSize: '0.82rem' }}>
            {error}
          </div>
        )}

        {createdManual ? (
          <div style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem', padding: '0.85rem', borderRadius: '10px', background: 'rgba(14,165,233,0.08)', border: '1px solid rgba(14,165,233,0.28)', marginBottom: '1rem' }}>
            <div style={{ fontSize: '0.85rem', fontWeight: 600 }}>One-Time Manual Invitation Link</div>
            <div style={{ fontSize: '0.78rem', color: '#bae6fd' }}>
              Deliver this link privately to <strong>{createdManual.email}</strong>. Expires: {new Date(createdManual.expires_at).toLocaleString()}. It will not be shown again.
            </div>
            <input type="text" readOnly value={createdManual.accept_url} style={{ width: '100%', padding: '0.5rem', borderRadius: '6px', background: '#020617', color: '#fff', fontSize: '0.78rem', border: '1px solid rgba(255,255,255,0.15)' }} />
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '0.5rem' }}>
              <Button type="button" variant="secondary" onClick={handleCopy}>{copied ? 'Copied' : 'Copy Link'}</Button>
              <Button type="button" variant="primary" onClick={handleClose}>Done</Button>
            </div>
          </div>
        ) : (
          <form onSubmit={handleSubmit} style={{ display: 'flex', flexDirection: 'column', gap: '0.85rem' }}>
            <Input label="Email" type="email" required value={email} onChange={(e) => setEmail(e.target.value)} placeholder="merchant@company.com" />
            <Input label="Full Name (optional)" type="text" value={name} onChange={(e) => setName(e.target.value)} placeholder="Merchant Name" />
            <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '0.65rem' }}>
              <label style={{ display: 'flex', flexDirection: 'column', gap: '0.35rem', fontSize: '0.85rem' }}>
                <span>Role</span>
                <select value={role} onChange={(e) => setRole(e.target.value)} style={{ padding: '0.55rem', borderRadius: '8px', background: '#020617', color: '#fff', border: '1px solid rgba(255,255,255,0.15)' }}>
                  <option value="user">User</option>
                  <option value="admin">Admin</option>
                </select>
              </label>
              <label style={{ display: 'flex', flexDirection: 'column', gap: '0.35rem', fontSize: '0.85rem' }}>
                <span>Delivery Mode</span>
                <select value={deliveryMode} onChange={(e) => setDeliveryMode(e.target.value)} style={{ padding: '0.55rem', borderRadius: '8px', background: '#020617', color: '#fff', border: '1px solid rgba(255,255,255,0.15)' }}>
                  <option value="email">Email (SMTP)</option>
                  <option value="manual">Manual Link (No SMTP)</option>
                </select>
              </label>
            </div>
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '0.65rem', marginTop: '0.25rem' }}>
              <Button type="button" variant="secondary" onClick={handleClose}>Cancel</Button>
              <Button type="submit" variant="primary" disabled={submitting}>{submitting ? 'Creating...' : deliveryMode === 'manual' ? 'Create Manual Link' : 'Send Invitation'}</Button>
            </div>
          </form>
        )}

        {invitations.length > 0 && (() => {
          const filtered = invitations.filter((inv) => {
            const matchQ = !invSearch.trim() || inv.email?.toLowerCase().includes(invSearch.trim().toLowerCase());
            const matchStatus = invStatus === 'all' || String(inv.status).toLowerCase() === invStatus;
            return matchQ && matchStatus;
          });
          return (
            <div style={{ marginTop: '1.25rem', borderTop: '1px solid rgba(255,255,255,0.1)', paddingTop: '0.85rem' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '0.5rem', marginBottom: '0.5rem', flexWrap: 'wrap' }}>
                <div style={{ fontSize: '0.82rem', fontWeight: 600 }}>Invitations ({filtered.length})</div>
                <div style={{ display: 'flex', gap: '0.4rem' }}>
                  <input
                    type="text"
                    value={invSearch}
                    onChange={(e) => setInvSearch(e.target.value)}
                    placeholder="Filter email..."
                    style={{ padding: '0.25rem 0.5rem', fontSize: '0.75rem', borderRadius: '6px', background: '#020617', color: '#fff', border: '1px solid rgba(255,255,255,0.15)' }}
                  />
                  <select
                    value={invStatus}
                    onChange={(e) => setInvStatus(e.target.value)}
                    style={{ padding: '0.25rem 0.45rem', fontSize: '0.75rem', borderRadius: '6px', background: '#020617', color: '#fff', border: '1px solid rgba(255,255,255,0.15)' }}
                  >
                    <option value="all">All</option>
                    <option value="pending">Pending</option>
                    <option value="accepted">Accepted</option>
                    <option value="revoked">Revoked</option>
                    <option value="expired">Expired</option>
                  </select>
                </div>
              </div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: '0.45rem', maxHeight: '190px', overflowY: 'auto' }}>
                {filtered.length === 0 ? (
                  <div style={{ fontSize: '0.76rem', color: 'var(--text-muted)', padding: '0.5rem 0' }}>No matching invitations.</div>
                ) : filtered.map((inv) => (
                  <div key={inv.id} style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '0.5rem', fontSize: '0.76rem', padding: '0.45rem 0.55rem', borderRadius: '6px', background: 'rgba(255,255,255,0.03)' }}>
                    <div style={{ minWidth: 0 }}>
                      <div style={{ fontWeight: 600, overflow: 'hidden', textOverflow: 'ellipsis' }}>{inv.email}</div>
                      <div style={{ color: 'var(--text-muted)', fontSize: '0.7rem' }}>
                        {inv.delivery_mode} · {inv.status} · exp {inv.expires_at ? new Date(inv.expires_at).toLocaleDateString() : 'n/a'}
                      </div>
                    </div>
                    {inv.status === 'pending' && (
                      <div style={{ display: 'flex', gap: '0.5rem', flexShrink: 0 }}>
                        {onResend && (
                          <button
                            type="button"
                            disabled={actionBusyId === inv.id}
                            onClick={async () => {
                              setActionBusyId(inv.id);
                              setError('');
                              try { await onResend(inv.id); } catch (err) { setError(err?.response?.data?.detail || 'Resend failed'); } finally { setActionBusyId(null); }
                            }}
                            style={{ color: '#7dd3fc', background: 'transparent', border: 'none', cursor: 'pointer', fontSize: '0.75rem' }}
                          >
                            Resend
                          </button>
                        )}
                        {onRevoke && (
                          <button
                            type="button"
                            disabled={actionBusyId === inv.id}
                            onClick={async () => {
                              if (!window.confirm(`Revoke pending invitation for ${inv.email}?`)) return;
                              setActionBusyId(inv.id);
                              setError('');
                              try { await onRevoke(inv.id); } catch (err) { setError(err?.response?.data?.detail || 'Revoke failed'); } finally { setActionBusyId(null); }
                            }}
                            style={{ color: '#fca5a5', background: 'transparent', border: 'none', cursor: 'pointer', fontSize: '0.75rem' }}
                          >
                            Revoke
                          </button>
                        )}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            </div>
          );
        })()}
      </div>
    </div>
  );
}
