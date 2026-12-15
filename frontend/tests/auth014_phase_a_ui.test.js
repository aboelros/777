import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';

const ROOT = path.resolve(import.meta.dirname, '..');
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), 'utf8');

test('no pravatar.cc stock avatars remain in messaging components', () => {
  for (const rel of [
    'src/features/messages/components/ConversationList.jsx',
    'src/features/messages/components/MessageFeed.jsx',
    'src/features/messages/components/MessageItem.jsx',
  ]) {
    const src = read(rel);
    assert.equal(src.includes('pravatar.cc'), false, `${rel} must not contain pravatar.cc`);
  }
});

test('Messages.jsx has no hardcoded mock conversations or messages fallback', () => {
  const src = read('src/features/messages/pages/Messages.jsx');
  assert.equal(src.includes('Alex Johnson'), false);
  assert.equal(src.includes('Sarah Connor'), false);
  assert.equal(src.includes('onTakeover'), true);
  assert.equal(src.includes('onReturnToAI'), true);
  assert.equal(src.includes('onToggleAI'), true);
});

test('api/messages.js uses PATCH toggle-ai with enabled query and POST takeover/return-to-ai', () => {
  const src = read('src/services/api/messages.js');
  assert.match(src, /toggle-ai\?enabled=/);
  assert.match(src, /method:\s*'PATCH'/);
  assert.match(src, /\/takeover/);
  assert.match(src, /\/return-to-ai/);
});

test('Login.jsx disables email, password, visibility toggle, and guards concurrent submits', () => {
  const src = read('src/features/auth/pages/Login.jsx');
  assert.match(src, /inFlightRef/);
  assert.match(src, /name="email"[\s\S]*?disabled=\{isLoading\}/);
  assert.match(src, /name="password"[\s\S]*?disabled=\{isLoading\}/);
  assert.match(src, /<button[\s\S]*?disabled=\{isLoading\}[\s\S]*?aria-label="Toggle password visibility"/);
  assert.match(src, /isLoading=\{isLoading\}/);
});
