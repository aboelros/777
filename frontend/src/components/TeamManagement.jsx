import { useState } from 'react';
import { Link } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { MailPlus, Search, Users } from 'lucide-react';
import { toast } from 'sonner';
import api from '@/services/api';
import { useAuthStore } from '@/store/authStore';
import { useProjectStore } from '@/store/projectStore';
import { useTranslation } from '@/lib/translations';
import Button from '@/components/ui/Button';

const field = 'min-w-0 rounded-xl border border-white/15 bg-slate-950 px-3 py-2.5 text-sm text-white focus:border-sky-400 focus:outline-none';
const panel = 'rounded-2xl border border-white/10 bg-slate-900/60 p-4 sm:p-6 space-y-4';
const rowStyle = 'flex flex-wrap items-center justify-between gap-3 py-4 border-t border-white/10';
const team = api.projects;

export default function TeamManagement() {
  const { currentProject, projects, setCurrentProject, loadProjects } = useProjectStore();
  const user = useAuthStore(s => s.user);
  const { language } = useTranslation();
  const ar = language === 'ar';
  const tr = (arabic, english) => ar ? arabic : english;
  const roles = {
    owner: tr('المالك', 'Owner'), admin: tr('مدير المشروع', 'Project admin'),
    moderator: tr('مشرف', 'Moderator'), worker: tr('موظف', 'Worker'),
  };
  const client = useQueryClient();
  const inboxKey = ['team-inbox', user?.id];
  const inbox = useQuery({ queryKey: inboxKey, queryFn: team.inbox, enabled: !!user?.id });
  const answer = useMutation({
    mutationFn: ({ id, decision }) => team.answer(id, decision),
    onSuccess: async result => {
      if (result?.project_id) {
        await loadProjects();
        await client.invalidateQueries({ queryKey: ['projects'] });
        const project = useProjectStore.getState().projects.find(p => p.id === result.project_id);
        if (project) setCurrentProject(project);
        toast.success(tr('انضممت للمشروع', 'Project joined'));
      } else toast.success(tr('تم رفض الدعوة', 'Invitation declined'));
    },
    onError: err => toast.error(err.message === 'Team seat limit reached'
      ? tr('اكتمل عدد الأعضاء. تواصل مع مالك المشروع.', 'No seats available. Contact the project owner.')
      : tr('تعذر الرد على الدعوة. حدّث الصفحة.', 'Unable to respond. Refresh your invitations.')),
    onSettled: () => client.invalidateQueries({ queryKey: inboxKey }),
  });
  return (
    <div className="mx-auto w-full max-w-5xl space-y-6 p-4 text-white sm:p-7" dir={ar ? 'rtl' : 'ltr'}>
      <header className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="flex items-center gap-3 text-2xl font-bold">
            <Users className="text-sky-400" />{tr('أعضاء الفريق', 'Team members')}
          </h1>
          <p className="mt-2 text-sm text-slate-400">{tr('لكل مشروع أعضاء وصلاحيات مستقلة.', 'Access is managed separately for each project.')}</p>
        </div>
        {projects.length > 0 && <select className={field + ' max-w-full'} value={currentProject?.id || ''}
          aria-label={tr('المشروع', 'Project')} onChange={ev => setCurrentProject(projects.find(p => p.id === ev.target.value))}>
          {projects.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}
        </select>}
      </header>
      {inbox.isError && <p role="alert">{tr('تعذر تحميل الدعوات', 'Invitations unavailable')}</p>}
      {inbox.data?.length > 0 && <section className={panel}>
        <h2 className="font-semibold text-sky-300">{tr('دعواتك', 'Your invitations')}</h2>
        {inbox.data.map(i => <div className={rowStyle} key={i.id}>
          <div className="min-w-0 break-words"><bdi>{i.project_name}</bdi> · {roles[i.role]}
            <p className="text-xs text-slate-400">{tr('تنتهي في ', 'Expires ')}{new Date(i.expires_at).toLocaleString(language)}</p>
          </div>
          <div className="flex gap-2">
            <Button disabled={answer.isPending} onClick={() => answer.mutate({id:i.id, decision:'accept'})}>{tr('قبول', 'Accept')}</Button>
            <Button disabled={answer.isPending} variant="outline" onClick={() => answer.mutate({id:i.id, decision:'decline'})}>{tr('رفض', 'Decline')}</Button>
          </div>
        </div>)}
      </section>}
      {currentProject?.id && user?.id
        ? <ProjectTeam key={user.id + currentProject.id} userId={user.id} project={currentProject} roles={roles} tr={tr} />
        : <p className={panel}>{tr('اختر مشروعًا أو اقبل دعوة للانضمام.', 'Select a project or accept an invitation.')}</p>}
    </div>
  );
}

function ProjectTeam({ project, userId, roles, tr }) {
  const [email, setEmail] = useState('');
  const [role, setRole] = useState('worker');
  const [mode, setMode] = useState('invite');
  const [search, setSearch] = useState('');
  const [error, setError] = useState('');
  const id = project.id;
  const owner = userId === project.owner_id;
  const client = useQueryClient();
  const key = ['project-team', userId, id];
  const members = useQuery({ queryKey: [...key, 'members'], queryFn: () => team.listMembers(id), staleTime: 0, refetchInterval: 30000 });
  const sent = useQuery({ queryKey: [...key, 'sent'], queryFn: () => team.sent(id), enabled: owner, refetchInterval: 30000 });
  const refresh = () => client.invalidateQueries({ queryKey: key });
  const change = useMutation({
    mutationFn: ({ run }) => run(),
    onMutate: () => setError(''),
    onSuccess: (_, action) => {
      if (action.grant) { setEmail(''); setRole('worker'); }
      toast.success(action.success);
    },
    onError: err => {
      const messages = {
        'Already a member': tr('الحساب عضو بالفعل.', 'Already a member.'),
        'Team seat limit reached': tr('وصلت للحد الأقصى لأعضاء الباقة.', 'Your plan has no available seats.'),
        'Invitation already pending': tr('في دعوة معلّقة للحساب ده.', 'This account has a pending invitation.'),
        'Cannot add or replace the owner': tr('لا يمكن إضافة المالك مرة أخرى.', 'The owner is already a member.'),
        'Active Automio account required': tr('استخدم بريد حساب أوتوميو نشط.', 'Use the email of an active Automio account.'),
      };
      setError(messages[err.message] || tr('تعذر حفظ التغيير. راجع البيانات والصلاحيات.', 'Could not save. Check access and input.'));
    },
    onSettled: refresh,
  });
  if (members.isLoading || sent.isLoading) return <p role="status">{tr('جارٍ التحميل…', 'Loading…')}</p>;
  if (members.isError || (owner && sent.isError) || !members.data?.length) return (
    <section className={panel} role="alert">
      <p>{tr('تعذر تحميل الفريق. تأكد من صلاحية الوصول.', 'Cannot load this team. Check your access.')}</p>
      <Button onClick={refresh}>{tr('إعادة المحاولة', 'Retry')}</Button>
    </section>
  );
  const seats = sent.data?.seats;
  const busy = change.isPending;
  const roleOptions = ['worker', 'moderator', 'admin'].map(r => <option key={r} value={r}>{roles[r]}</option>);
  const filtered = members.data.filter(m => [m.name, m.email, roles[m.role]].join(' ').toLowerCase().includes(search.trim().toLowerCase()));
  const invite = mode === 'invite';
  const grant = e => {
    e.preventDefault();
    if (!invite && !window.confirm(tr('منح وصول فوري إلى ', 'Grant immediate access to ') + project.name + ' — ' + email + ' · ' + roles[role] + '?')) return;
    change.mutate({ grant: true, run: () => team.grant(id, {email: email.trim(), role, mode}),
      success: invite ? tr('تم إرسال الدعوة داخل أوتوميو', 'Invitation sent in Automio') : tr('تمت إضافة العضو', 'Member added') });
  };
  return <>
    {owner && <section className={panel}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="font-semibold">{tr('إضافة عضو', 'Add member')}</h2>
        {seats && <Link className="text-sm text-sky-300 underline underline-offset-4" to="/subscription">
          {tr('مقاعد الحساب', 'Account seats')} <bdi>{seats.used} / {seats.limit >= 999999 ? '∞' : seats.limit}</bdi>
        </Link>}
      </div>
      <form className="flex flex-wrap items-end gap-3" onSubmit={grant}>
        <label className="flex min-w-0 grow basis-52 flex-col gap-2 text-sm text-slate-300">
          {tr('بريد حساب أوتوميو', 'Automio account email')}
          <input className={field} dir="ltr" type="email" required maxLength={255} placeholder="name@company.com"
            value={email} onChange={e => setEmail(e.target.value)} disabled={busy}/>
        </label>
        <label className="flex flex-col gap-2 text-sm text-slate-300">{tr('الدور', 'Role')}
          <select className={field} value={role} onChange={e => setRole(e.target.value)} disabled={busy}>{roleOptions}</select>
        </label>
        <label className="flex flex-col gap-2 text-sm text-slate-300">{tr('طريقة الإضافة', 'Access method')}
          <select className={field} value={mode} onChange={e => setMode(e.target.value)} disabled={busy}>
            <option value="invite">{tr('دعوة داخل التطبيق', 'In-app invitation')}</option>
            <option value="add">{tr('إضافة مباشرة', 'Immediate access')}</option>
          </select>
        </label>
        <Button type="submit" leftIcon={MailPlus} isLoading={busy}>{invite ? tr('إرسال دعوة', 'Send invitation') : tr('إضافة الآن', 'Add now')}</Button>
      </form>
      <p className="text-xs leading-5 text-slate-400">{invite
        ? tr('الدعوة تظهر في صفحة الفريق لمدة ٧ أيام. يتم حجز المقعد عند القبول.', 'Invitations appear on this page for seven days. Seats are allocated on acceptance.')
        : tr('الحساب هيقدر يفتح المشروع فورًا بدون دعوة.', 'This account gets access immediately.')} {tr('كل شخص يُحسب مرة واحدة عبر مشاريعك، والمالك لا يُحسب.', 'Each collaborator counts once across your projects. The owner is excluded.')}</p>
    </section>}
    {error && <p className="text-sm text-rose-300" role="alert">{error}</p>}
    {owner && sent.data?.items.length > 0 && <section className={panel}>
      <h2 className="font-semibold">{tr('دعوات معلّقة', 'Pending invitations')}</h2>
      {sent.data.items.map(i => <div key={i.id} className={rowStyle}>
        <span className="break-all"><bdi>{i.email}</bdi> · {roles[i.role]}</span>
        <Button variant="outline" size="sm" disabled={busy} onClick={() => change.mutate({
          run: () => team.revoke(id, i.id), success: tr('تم إلغاء الدعوة', 'Invitation revoked'),
        })}>{tr('إلغاء الدعوة', 'Revoke invitation')}</Button>
      </div>)}
    </section>}
    <section className={panel}>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 className="font-semibold">{tr('الفريق', 'Members')} · {members.data.length}</h2>
        <label className="flex min-w-0 items-center gap-2 text-slate-400">
          <Search size={17}/><input type="search" className={field + ' w-full'} value={search} onChange={e => setSearch(e.target.value)}
            aria-label={tr('بحث في الفريق', 'Search team')} placeholder={tr('بحث في الفريق', 'Search team')} />
        </label>
      </div>
      {filtered.length === 0 && <p>{tr('لا توجد نتائج', 'No results')}</p>}
      {filtered.map(m => {
        const title = m.name || m.email || roles[m.role];
        return <div className={rowStyle} key={m.user_id}>
          <div className="flex min-w-0 items-center gap-3">
            <span className="grid h-10 w-10 shrink-0 place-items-center rounded-full bg-sky-400/10 font-bold text-sky-300">{title[0].toUpperCase()}</span>
            <div className="min-w-0 break-all"><bdi>{title}</bdi>
              {m.email && m.name && <p className="text-xs text-slate-400"><bdi>{m.email}</bdi></p>}
            </div>
          </div>
          {owner && m.role !== 'owner' ? <div className="flex flex-wrap items-center gap-2">
            <select className={field} aria-label={tr('دور ', 'Role for ') + title} value={m.role} disabled={busy}
              onChange={e => {
                const next = e.target.value;
                if (next === 'admin' && !window.confirm(tr('تعيين مدير للمشروع؟ ', 'Make project admin? ') + title)) return;
                change.mutate({run: () => team.updateMemberRole(id, m.user_id, next), success: tr('تم تغيير الدور', 'Role changed')});
              }}>{roleOptions}</select>
            <Button disabled={busy} size="sm" variant="danger" onClick={() => {
              if (window.confirm(tr('إلغاء وصول ', 'Remove access for ') + title + ' — ' + project.name + '?'))
                change.mutate({run: () => team.removeMember(id, m.user_id), success: tr('تمت الإزالة', 'Access removed')});
            }}>{tr('إزالة', 'Remove')}</Button>
          </div> : <span className="text-sm text-sky-300">{roles[m.role]}</span>}
        </div>;
      })}
    </section>
  </>;
}
