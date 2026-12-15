/**
 * Administrative action audit log table showing historical operations.
 * Fully responsive with mobile horizontal touch scrolling.
 */

import React, { useState } from 'react';
import Card from '@/components/ui/Card';
import Badge from '@/components/ui/Badge';
import Button from '@/components/ui/Button';

export default function AuditLogsTable({ logs = [], page = 1, total = 0, onPageChange }) {
  const [filterText, setFilterText] = useState('');
  const filtered = logs.filter((item) => {
    const q = filterText.trim().toLowerCase();
    if (!q) return true;
    return (
      String(item.action || '').toLowerCase().includes(q) ||
      String(item.performed_by || '').toLowerCase().includes(q) ||
      String(item.details || '').toLowerCase().includes(q)
    );
  });

  if (logs.length === 0) {
    return (
      <Card title="Administrative Audit Trail" subtitle="Chronological record of privileged system actions">
        <div style={{ textAlign: 'center', padding: '2rem', color: 'var(--text-muted)' }}>
          No privileged administrative events recorded yet.
        </div>
      </Card>
    );
  }

  return (
    <Card title="Administrative Audit Trail" subtitle="Immutable chronological log of privileged operations" noPadding>
      <div style={{ padding: '0.85rem 1.25rem', borderBottom: '1px solid var(--border)', display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '0.75rem', flexWrap: 'wrap' }}>
        <input
          type="text"
          value={filterText}
          onChange={(e) => setFilterText(e.target.value)}
          placeholder="Filter by action, actor, or details..."
          style={{ maxWidth: '320px', width: '100%', padding: '0.45rem 0.75rem', borderRadius: '8px', background: 'rgba(255,255,255,0.04)', color: 'var(--text-primary)', border: '1px solid var(--border)', fontSize: '0.82rem' }}
        />
        <span style={{ fontSize: '0.78rem', color: 'var(--text-muted)' }}>
          {total > 0 ? `${total} total events` : `${filtered.length} shown`}
        </span>
      </div>
      <div className="table-responsive-container">
        <table style={{ width: '100%', minWidth: '600px', borderCollapse: 'collapse', textAlign: 'left' }}>
          <thead>
            <tr style={{ borderBottom: '1px solid var(--border)', background: 'rgba(255, 255, 255, 0.02)' }}>
              <th style={{ padding: '0.85rem 1.25rem', fontSize: '0.75rem', color: 'var(--text-muted)', textTransform: 'uppercase' }}>Action</th>
              <th style={{ padding: '0.85rem 1.25rem', fontSize: '0.75rem', color: 'var(--text-muted)', textTransform: 'uppercase' }}>Administrator</th>
              <th style={{ padding: '0.85rem 1.25rem', fontSize: '0.75rem', color: 'var(--text-muted)', textTransform: 'uppercase' }}>Details</th>
              <th style={{ padding: '0.85rem 1.25rem', fontSize: '0.75rem', color: 'var(--text-muted)', textTransform: 'uppercase' }}>Timestamp</th>
            </tr>
          </thead>
          <tbody>
            {filtered.map((item, idx) => (
              <tr key={item.id || idx} style={{ borderBottom: '1px solid var(--border)' }}>
                <td style={{ padding: '0.9rem 1.25rem' }}>
                  <Badge variant="primary">{item.action}</Badge>
                </td>
                <td style={{ padding: '0.9rem 1.25rem', fontSize: '0.85rem', fontWeight: 500, color: 'var(--text-primary)' }}>
                  {item.performed_by}
                </td>
                <td style={{ padding: '0.9rem 1.25rem', fontSize: '0.85rem', color: 'var(--text-secondary)' }}>
                  {item.details}
                </td>
                <td style={{ padding: '0.9rem 1.25rem', fontSize: '0.8rem', color: 'var(--text-muted)', whiteSpace: 'nowrap' }}>
                  {item.timestamp ? new Date(item.timestamp).toLocaleString() : 'N/A'}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {onPageChange && (
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', padding: '0.75rem 1.25rem', borderTop: '1px solid var(--border)', fontSize: '0.8rem', color: 'var(--text-secondary)' }}>
          <span>Page {page}</span>
          <div style={{ display: 'flex', gap: '0.5rem' }}>
            <Button variant="secondary" size="sm" disabled={page <= 1} onClick={() => onPageChange(Math.max(1, page - 1))}>
              Previous
            </Button>
            <Button variant="secondary" size="sm" disabled={logs.length < 20} onClick={() => onPageChange(page + 1)}>
              Next
            </Button>
          </div>
        </div>
      )}
    </Card>
  );
}
