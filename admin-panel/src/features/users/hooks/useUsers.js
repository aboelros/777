/**
 * Hook for administrative user CRUD operations and status mutations.
 */

import { useState, useEffect } from 'react';
import { adminApi } from '@/lib/api';

export function useUsers(searchQuery = '', page = 1) {
  const [users, setUsers] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  const fetchUsers = async () => {
    try {
      setLoading(true);
      setError(null);
      const res = await adminApi.getUsers(searchQuery, page);
      setUsers(res.data);
    } catch (err) {
      setUsers([]);
      setError(err?.response?.data?.detail || err?.message || 'Failed to load users');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchUsers();
  }, [searchQuery, page]);

  const createUser = async (payload) => {
    const res = await adminApi.createUser(payload);
    await fetchUsers();
    return res.data;
  };

  const updateUser = async (userId, payload) => {
    const res = await adminApi.updateUser(userId, payload);
    await fetchUsers();
    return res.data;
  };

  const resetPassword = async (userId, newPassword) => {
    await adminApi.resetPassword(userId, newPassword);
  };

  const deleteUser = async (userId) => {
    await adminApi.deleteUser(userId);
    await fetchUsers();
  };

  const [invitations, setInvitations] = useState([]);

  const fetchInvitations = async () => {
    try {
      const res = await adminApi.getInvitations();
      setInvitations(Array.isArray(res.data) ? res.data : []);
    } catch {
      setInvitations([]);
    }
  };

  const inviteUser = async (payload) => {
    const res = await adminApi.createInvitation(payload);
    await fetchInvitations();
    return res.data;
  };

  const resendInvitation = async (invitationId) => {
    const res = await adminApi.resendInvitation(invitationId);
    await fetchInvitations();
    return res.data;
  };

  const revokeInvitation = async (invitationId) => {
    const res = await adminApi.revokeInvitation(invitationId);
    await fetchInvitations();
    return res.data;
  };

  return {
    users,
    invitations,
    loading,
    error,
    refetch: fetchUsers,
    fetchInvitations,
    createUser,
    updateUser,
    resetPassword,
    deleteUser,
    inviteUser,
    resendInvitation,
    revokeInvitation,
  };
}
