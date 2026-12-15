import { useEffect, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { AlertCircle, CheckCircle2 } from 'lucide-react';
import { auth } from '@/lib/api';
import Logo from '@/components/brand/Logo';
import Button from '@/components/ui/Button';

export default function VerifyEmail() {
  const [searchParams] = useSearchParams();
  const [token] = useState(() => (searchParams.get('token') || '').trim());
  const [status, setStatus] = useState('verifying');
  const [email, setEmail] = useState('');
  const [error, setError] = useState('');

  useEffect(() => {
    if (window.location.search) {
      window.history.replaceState({}, document.title, window.location.pathname);
    }
    let mounted = true;
    async function run() {
      if (!token) {
        if (mounted) {
          setStatus('error');
          setError('Missing verification token.');
        }
        return;
      }
      try {
        const res = await auth.completeEmailVerification(token);
        if (mounted) {
          setEmail(res.data?.email || '');
          setStatus('verified');
        }
      } catch (err) {
        if (mounted) {
          setStatus('error');
          setError(err?.response?.data?.detail || 'Verification link is invalid or expired.');
        }
      }
    }
    run();
    return () => {
      mounted = false;
    };
  }, [token]);

  return (
    <div className="min-h-screen bg-[#030712] text-white flex items-center justify-center p-4">
      <div className="w-full max-w-md rounded-2xl bg-[#0f172a]/90 border border-white/10 p-8 shadow-2xl text-center space-y-4">
        <div className="flex flex-col items-center">
          <Logo size={36} />
          <h1 className="text-2xl font-bold mt-4">Email Verification</h1>
        </div>
        {status === 'verifying' && <p className="text-sm text-slate-300 py-4">Verifying your email address...</p>}
        {status === 'verified' && (
          <>
            <div className="mx-auto w-12 h-12 rounded-full bg-emerald-500/15 border border-emerald-500/30 flex items-center justify-center text-emerald-400">
              <CheckCircle2 className="w-6 h-6" />
            </div>
            <p className="text-sm text-slate-300">
              Email verified for <span className="font-medium text-white">{email}</span>. Your account is now active.
            </p>
            <Link to="/login" className="block"><Button className="w-full">Continue to Login</Button></Link>
          </>
        )}
        {status === 'error' && (
          <>
            <div className="mx-auto w-12 h-12 rounded-full bg-rose-500/15 border border-rose-500/30 flex items-center justify-center text-rose-400">
              <AlertCircle className="w-6 h-6" />
            </div>
            <p className="text-sm text-rose-300">{error}</p>
            <Link to="/login" className="block"><Button variant="secondary" className="w-full">Return to Login</Button></Link>
          </>
        )}
      </div>
    </div>
  );
}
