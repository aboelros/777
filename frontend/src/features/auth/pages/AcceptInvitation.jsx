import { useEffect, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { AlertCircle, CheckCircle2, Lock, Shield, User } from 'lucide-react';
import { auth } from '@/lib/api';
import Logo from '@/components/brand/Logo';
import Button from '@/components/ui/Button';
import Input from '@/components/ui/Input';

export default function AcceptInvitation() {
  const [searchParams] = useSearchParams();
  const [token] = useState(() => (searchParams.get('token') || '').trim());

  const [checking, setChecking] = useState(true);
  const [inviteInfo, setInviteInfo] = useState(null);
  const [name, setName] = useState('');
  const [password, setPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');
  const [completedEmail, setCompletedEmail] = useState('');
  const [completedStatus, setCompletedStatus] = useState('verified');

  useEffect(() => {
    if (window.location.search) {
      window.history.replaceState({}, document.title, window.location.pathname);
    }
    let mounted = true;
    async function validate() {
      if (!token) {
        if (mounted) {
          setInviteInfo({ valid: false, status: 'invalid' });
          setChecking(false);
        }
        return;
      }
      try {
        const res = await auth.validateInvitation(token);
        if (mounted) {
          setInviteInfo(res.data);
          if (res.data?.name) setName(res.data.name);
        }
      } catch {
        if (mounted) setInviteInfo({ valid: false, status: 'invalid' });
      } finally {
        if (mounted) setChecking(false);
      }
    }
    validate();
    return () => {
      mounted = false;
    };
  }, [token]);

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError('');
    if (password !== password.trim()) {
      setError('Password cannot start or end with spaces.');
      return;
    }
    if (password.length < 8 || !/[A-Z]/.test(password) || !/[a-z]/.test(password) || !/\d/.test(password)) {
      setError('Password must be at least 8 characters and include uppercase, lowercase, and a digit.');
      return;
    }
    if (password !== confirmPassword) {
      setError('Passwords do not match.');
      return;
    }
    setSubmitting(true);
    try {
      const res = await auth.acceptInvitation({ token, password, name: name.trim() || undefined });
      setCompletedStatus(res.data?.status || 'verified');
      setCompletedEmail(res.data?.email || '');
    } catch (err) {
      setError(err?.response?.data?.detail || err?.message || 'Unable to accept invitation.');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="min-h-screen bg-[#030712] text-white flex items-center justify-center p-4">
      <div className="w-full max-w-md rounded-2xl bg-[#0f172a]/90 border border-white/10 p-8 shadow-2xl">
        <div className="flex flex-col items-center mb-6 text-center">
          <Logo size={36} />
          <h1 className="text-2xl font-bold mt-4">Accept Automio Invitation</h1>
          <p className="text-sm text-slate-400 mt-1">Verify your email invitation and set your workspace password.</p>
        </div>

        {checking && (
          <div className="py-8 text-center text-slate-300 text-sm">Verifying invitation token...</div>
        )}

        {!checking && completedEmail && (
          <div className="space-y-4 text-center">
            <div className="mx-auto w-12 h-12 rounded-full bg-emerald-500/15 border border-emerald-500/30 flex items-center justify-center text-emerald-400">
              <CheckCircle2 className="w-6 h-6" />
            </div>
            <h2 className="text-lg font-semibold text-emerald-300">
              {completedStatus === 'pending_email_verification'
                ? 'Password Set — Email Verification Pending'
                : 'Account Verified & Created'}
            </h2>
            <p className="text-sm text-slate-300">
              {completedStatus === 'pending_email_verification' ? (
                <>
                  Your password for <span className="font-medium text-white">{completedEmail}</span> has been saved.
                  Your account remains restricted until email ownership is verified.
                </>
              ) : (
                <>
                  Your account for <span className="font-medium text-white">{completedEmail}</span> is now active.
                </>
              )}
            </p>
            <Link to="/login" className="block">
              <Button className="w-full">Continue to Login</Button>
            </Link>
          </div>
        )}

        {!checking && !completedEmail && !inviteInfo?.valid && (
          <div className="space-y-4 text-center">
            <div className="mx-auto w-12 h-12 rounded-full bg-rose-500/15 border border-rose-500/30 flex items-center justify-center text-rose-400">
              <AlertCircle className="w-6 h-6" />
            </div>
            <h2 className="text-lg font-semibold text-rose-300">
              {inviteInfo?.status === 'expired'
                ? 'Invitation Expired'
                : inviteInfo?.status === 'consumed'
                ? 'Invitation Already Used'
                : inviteInfo?.status === 'revoked'
                ? 'Invitation Revoked'
                : 'Invalid Invitation Link'}
            </h2>
            <p className="text-sm text-slate-400">
              This invitation link cannot be used. Contact your Automio administrator for a new invitation.
            </p>
            <Link to="/login" className="block">
              <Button variant="secondary" className="w-full">Return to Login</Button>
            </Link>
          </div>
        )}

        {!checking && !completedEmail && inviteInfo?.valid && (
          <form onSubmit={handleSubmit} className="space-y-4">
            <div className="rounded-lg bg-sky-500/10 border border-sky-500/20 px-3 py-2 text-xs text-sky-200 flex items-center gap-2">
              <Shield className="w-4 h-4 shrink-0" />
              <span>Invited account: <strong>{inviteInfo.masked_email}</strong></span>
            </div>

            {error && (
              <div className="rounded-lg bg-rose-500/10 border border-rose-500/30 px-3 py-2 text-xs text-rose-300 flex items-center gap-2">
                <AlertCircle className="w-4 h-4 shrink-0" />
                <span>{error}</span>
              </div>
            )}

            <Input
              label="Full Name (optional)"
              type="text"
              value={name}
              onChange={(e) => setName(e.target.value)}
              icon={User}
              placeholder="Your name"
            />
            <Input
              label="Password"
              type="password"
              required
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              icon={Lock}
              placeholder="Min 8 chars, upper, lower, digit"
            />
            <Input
              label="Confirm Password"
              type="password"
              required
              value={confirmPassword}
              onChange={(e) => setConfirmPassword(e.target.value)}
              icon={Lock}
              placeholder="Re-enter password"
            />
            <Button type="submit" className="w-full" disabled={submitting}>
              {submitting ? 'Creating Account...' : 'Activate Account'}
            </Button>
          </form>
        )}
      </div>
    </div>
  );
}
