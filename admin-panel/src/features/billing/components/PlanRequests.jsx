import { useEffect, useState } from 'react';
import { adminApi } from '@/lib/api';
import Card from '@/components/ui/Card';
import Button from '@/components/ui/Button';

export default function PlanRequests({ onReviewed }) {
  const [items, setItems] = useState(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [selected, setSelected] = useState(null);
  const [reference, setReference] = useState('');
  const [revision, refresh] = useState(0);
  const reload = () => refresh(n => n + 1);
  useEffect(() => {
    let live = true;
    adminApi.getPlanRequests().then(({ data }) => {
      if (live) setItems(data.items);
    }).catch(() => {
      if (live) {
        setItems(null);
        setError('Unable to load plan requests.');
      }
    });
    return () => { live = false; };
  }, [revision]);

  async function review(item, decision) {
    const approval = decision === 'approve';
    const summary = [item.email, item.tier, item.billing_cycle, 'USD ' + item.price_usd].join(' · ');
    if (!window.confirm((approval ? 'Activate this manual term now?' : 'Decline this request?') + '\n' + summary)) return;
    setBusy(true);
    setError('');
    try {
      await adminApi.reviewPlanRequest(item.id, { decision, reference: approval ? reference.trim() : null });
      setSelected(null);
      setReference('');
      onReviewed();
    } catch (err) {
      const detail = err.response?.data?.detail;
      setError(typeof detail === 'string' ? detail : 'Review failed. Verify the reference and request status.');
    } finally {
      reload();
      setBusy(false);
    }
  }

  return (
    <Card title="Plan change requests" subtitle="Oldest pending requests first, up to 100">
      <div style={{ display: 'grid', gap: '1rem' }}>
        <p style={{ fontSize: '0.85rem', color: 'var(--text-secondary)' }}>
          Verify the settlement or authorization outside Automio before activating access.
          Approval starts a manual term immediately. It does not charge a card or record revenue.
        </p>
        <div>
          <Button variant="secondary" size="sm" disabled={busy} onClick={() => { setError(''); reload(); }}>Refresh</Button>
        </div>
        {error && <p role="alert" style={{ color: 'var(--danger)' }}>{error}</p>}
        {!items && !error && <p>Loading requests…</p>}
        {items?.length === 0 && <p>No pending requests.</p>}
        {items?.map(item => (
          <div key={item.id} style={{ display:'flex', flexWrap:'wrap', gap:'1rem', alignItems:'center',
            justifyContent:'space-between', borderTop:'1px solid var(--border)', paddingTop:'1rem' }}>
            <div style={{ overflowWrap:'anywhere' }}>
              <strong>{item.email}</strong>
              <p>{item.tier} · {item.billing_cycle} · USD {Number(item.price_usd).toFixed(2)}</p>
              <small>{new Date(item.created_at).toLocaleString()}</small>
            </div>
            <div style={{ display:'flex', flexWrap:'wrap', gap:'0.5rem' }}>
              {selected === item.id ? <form style={{ display:'flex', flexWrap:'wrap', gap:'0.5rem' }}
                onSubmit={e => { e.preventDefault(); void review(item, 'approve'); }}>
                <input aria-label="Settlement or authorization reference" placeholder="Reference ID only"
                  required minLength={5} maxLength={80} value={reference} disabled={busy}
                  onChange={e => setReference(e.target.value)} />
                <Button type="submit" size="sm" disabled={busy || reference.trim().length < 5}>Confirm activation</Button>
                <Button size="sm" variant="secondary" disabled={busy} onClick={() => setSelected(null)}>Back</Button>
              </form> : <>
                <Button size="sm" disabled={busy} onClick={() => { setSelected(item.id); setReference(''); }}>Review</Button>
                <Button size="sm" variant="danger" disabled={busy} onClick={() => review(item, 'decline')}>Decline</Button>
              </>}
            </div>
          </div>
        ))}
      </div>
    </Card>
  );
}
