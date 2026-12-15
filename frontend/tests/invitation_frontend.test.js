import test from 'node:test';
import assert from 'node:assert';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

test('AcceptInvitation page exists and enforces password + confirmation', () => {
  const src = fs.readFileSync(path.join(__dirname, '../src/features/auth/pages/AcceptInvitation.jsx'), 'utf8');
  assert.ok(src.includes('validateInvitation'));
  assert.ok(src.includes('acceptInvitation'));
  assert.ok(src.includes('Passwords do not match'));
  assert.ok(src.includes('Account Verified'));
  assert.ok(src.includes('history.replaceState'));
  const apiSrc = fs.readFileSync(path.join(__dirname, '../src/lib/api.js'), 'utf8');
  assert.ok(apiSrc.includes("api.post('/api/v1/auth/invitations/validate'"));
});

test('App.jsx registers public /accept-invitation and /verify-email routes', () => {
  const appSrc = fs.readFileSync(path.join(__dirname, '../src/App.jsx'), 'utf8');
  assert.ok(appSrc.includes('path="/accept-invitation"'));
  assert.ok(appSrc.includes('path="/verify-email"'));
  const verifySrc = fs.readFileSync(path.join(__dirname, '../src/features/auth/pages/VerifyEmail.jsx'), 'utf8');
  assert.ok(verifySrc.includes('completeEmailVerification'));
  assert.ok(verifySrc.includes('history.replaceState'));
});
