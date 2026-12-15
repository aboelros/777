/**
 * Platform user management page with search, creation modal, and status mutation triggers.
 */

import React, { useState } from 'react';
import { Plus, Search } from 'lucide-react';
import Card from '@/components/ui/Card';
import Button from '@/components/ui/Button';
import Input from '@/components/ui/Input';
import { useUsers } from '../hooks/useUsers';
import UserTable from '../components/UserTable';
import UserModal from '../components/UserModal';
import ResetPasswordModal from '../components/ResetPasswordModal';
import UserDetailDrawer from '../components/UserDetailDrawer';
import InviteUserModal from '../components/InviteUserModal';

export default function UsersPage() {
  const [search, setSearch] = useState('');
  const [page, setPage] = useState(1);
  const {
    users,
    invitations,
    loading,
    error,
    fetchInvitations,
    createUser,
    updateUser,
    resetPassword,
    deleteUser,
    inviteUser,
    resendInvitation,
    revokeInvitation,
  } = useUsers(search, page);

  const [modalState, setModalState] = useState({ isOpen: false, user: null });
  const [inviteOpen, setInviteOpen] = useState(false);
  const [resetModalState, setResetModalState] = useState({ isOpen: false, user: null });
  const [inspectState, setInspectState] = useState({ isOpen: false, user: null });

  const handleCreateOrUpdate = async (formData) => {
    if (modalState.user) {
      await updateUser(modalState.user.id, {
        name: formData.name,
        role: formData.role,
        is_active: formData.is_active,
      });
    } else {
      await createUser(formData);
    }
  };

  const handleDeactivate = async (user) => {
    if (window.confirm(`Are you sure you want to suspend account: ${user.email}?`)) {
      await deleteUser(user.id);
    }
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '1.5rem', width: '100%', minWidth: 0 }}>
      {/* Header */}
      <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', flexWrap: 'wrap', gap: '1rem' }}>
        <div>
          <h1 style={{ fontSize: '1.65rem', fontWeight: 800, color: 'var(--text-primary)', letterSpacing: '-0.02em' }}>
            User Accounts & RBAC
          </h1>
          <p style={{ fontSize: '0.875rem', color: 'var(--text-secondary)', marginTop: '0.25rem' }}>
            Manage platform merchants, role assignments, passwords, and security status
          </p>
        </div>

        <div style={{ display: 'flex', gap: '0.65rem' }}>
          <Button
            variant="secondary"
            onClick={() => {
              fetchInvitations();
              setInviteOpen(true);
            }}
          >
            Send Invitation
          </Button>
          <Button
            variant="primary"
            icon={Plus}
            onClick={() => setModalState({ isOpen: true, user: null })}
          >
            New Merchant
          </Button>
        </div>
      </div>

      {error && (
        <div style={{ padding: '1rem', background: 'rgba(239, 68, 68, 0.1)', color: 'var(--danger)', borderRadius: 'var(--radius-md)' }}>
          {error}
        </div>
      )}

      {/* Main Table Card */}
      <Card noPadding>
        <div style={{ padding: '1.25rem 1.5rem', borderBottom: '1px solid var(--border)' }}>
          <div style={{ maxWidth: '400px' }}>
            <Input
              icon={Search}
              placeholder="Search by name or email address..."
              value={search}
              onChange={(e) => {
                setSearch(e.target.value);
                setPage(1);
              }}
            />
          </div>
        </div>

        <UserTable
          users={users}
          loading={loading}
          onInspect={(u) => setInspectState({ isOpen: true, user: u })}
          onEdit={(u) => setModalState({ isOpen: true, user: u })}
          onResetPassword={(u) => setResetModalState({ isOpen: true, user: u })}
          onDeactivate={handleDeactivate}
        />

        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', padding: '0.85rem 1.25rem', borderTop: '1px solid var(--border)', fontSize: '0.82rem', color: 'var(--text-secondary)' }}>
          <span>Page {page} · {users.length} shown</span>
          <div style={{ display: 'flex', gap: '0.5rem' }}>
            <Button variant="secondary" size="sm" disabled={page <= 1 || loading} onClick={() => setPage((p) => Math.max(1, p - 1))}>
              Previous
            </Button>
            <Button variant="secondary" size="sm" disabled={users.length < 50 || loading} onClick={() => setPage((p) => p + 1)}>
              Next
            </Button>
          </div>
        </div>
      </Card>

      {/* Modals */}
      <UserModal
        isOpen={modalState.isOpen}
        onClose={() => setModalState({ isOpen: false, user: null })}
        onSubmit={handleCreateOrUpdate}
        initialUser={modalState.user}
      />

      <ResetPasswordModal
        isOpen={resetModalState.isOpen}
        onClose={() => setResetModalState({ isOpen: false, user: null })}
        user={resetModalState.user}
        onReset={resetPassword}
      />

      <UserDetailDrawer
        isOpen={inspectState.isOpen}
        onClose={() => setInspectState({ isOpen: false, user: null })}
        user={inspectState.user}
        onEdit={(u) => setModalState({ isOpen: true, user: u })}
        onResetPassword={(u) => setResetModalState({ isOpen: true, user: u })}
      />

      <InviteUserModal
        isOpen={inviteOpen}
        onClose={() => setInviteOpen(false)}
        onInvite={inviteUser}
        invitations={invitations}
        onResend={resendInvitation}
        onRevoke={revokeInvitation}
      />
    </div>
  );
}
