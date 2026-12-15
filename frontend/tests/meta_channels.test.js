import test from 'node:test';
import assert from 'node:assert/strict';
import { metaChoices } from '../src/features/social/metaChoices.js';

const all = ['instagram', 'whatsapp', 'facebook'];
const pages = [{ id: 'page' }, { id: 'linked', instagram_business_account: { id: 'ig' } }];
const numbers = [{ id: 'wa' }];
for (const channel of all) {
  test(channel + ' only', () => {
    const result = metaChoices([channel], all, pages, numbers, 'tiktok');
    assert.deepEqual(result.available, [channel]);
    assert.equal(result.activeTab, channel);
    assert.deepEqual(result.displayedAccounts,
      channel === 'instagram' ? pages.slice(1) : channel === 'facebook' ? pages : numbers);
  });
}
test('combined permissions preserve eligible selection', () => {
  assert.equal(metaChoices(all, all, pages, numbers).activeTab, 'instagram');
  assert.equal(metaChoices(all, all, pages, numbers, 'facebook').activeTab, 'facebook');
});
test('revocation and no matching assets', () => {
  assert.equal(metaChoices(all, ['instagram'], [pages[0]], numbers).activeTab, null);
  assert.equal(metaChoices([], all, pages, numbers).activeTab, null);
  assert.equal(metaChoices(['whatsapp'], all, pages, numbers, 'facebook').activeTab, 'whatsapp');
  assert.deepEqual(metaChoices(all, [], pages, numbers).displayedAccounts, []);
});


import { capacityText, connectionError, refreshSlots, notifyVerification, usesGateway } from '../src/features/integrations/slotFeedback.js';
import { readFileSync } from 'node:fs';

test('capacity feedback distinguishes full, expired and missing subscriptions', () => {
  const t = key => key;
  assert.equal(capacityText(t, null), '');
  assert.equal(capacityText(t, {used: 2, limit: 3}), 'integrations.slots 2 / 3');
  assert.match(capacityText(t, {used: 3, limit: 3, reason: 'integration_limit_reached'}), /3 \/ 3 · .*limit_reached/);
  assert.equal(capacityText(t, {reason: 'subscription_required'}), 'integrations.subscription_required');
  assert.equal(connectionError(t, new Error('trial_expired')), 'integrations.trial_expired');
  assert.equal(connectionError(t, new Error('unknown')), 'integrations.connection_failed');
});

test('slot refresh is project scoped', () => {
  const keys = [];
  refreshSlots({invalidateQueries: ({queryKey}) => keys.push(queryKey)}, 'one');
  assert.deepEqual(keys, [['channel-capabilities','one'], ['integrations','one']]);
});

test('slot messages have English and Arabic strings', () => {
  const source = readFileSync(new URL('../src/lib/translations.js', import.meta.url), 'utf8');
  for (const key of ['slots','subscription_required','trial_expired','integration_limit_reached',
    'integration_disabled','integration_record_conflict','integration_admission_unavailable','connection_failed',
    'verification_pending','verification_qr','verification_failed','verification_disconnected',
    'integration_verification_superseded','connect_success']) {
    const entries = source.split('\n').filter(line => line.trim().startsWith(key + ':'));
    assert.ok(entries.some(line => /[a-zA-Z]/.test(line.split(':')[1])), key);
    assert.ok(entries.some(line => /[ء-ي]/.test(line)), key);
  }
});


for (const [label, result, level, key] of [
  ['connected', {status: 'connected'}, 'success', 'connect_success'],
  ['pending', {status: 'pending'}, 'info', 'verification_pending'],
  ['failed', {status: 'error'}, 'error', 'verification_failed'],
  ['disconnected', {status: 'disconnected'}, 'info', 'verification_disconnected'],
  ['manual success', {status: 'success', integration_status: 'connected'}, 'success', 'connect_success'],
  ['manual pending', {status: 'pending', integration_status: 'pending'}, 'info', 'verification_pending'],
  ['failed retry', {status: 'error', integration_status: 'connected'}, 'error', 'verification_failed'],
  ['unknown', {}, 'error', 'verification_failed'],
  ['no response', null, 'error', 'verification_failed'],
  ['gateway QR', {status: 'pending', provider: 'whatsapp', extra_data: {provider: 'baileys'}},
    'info', 'verification_qr'],
]) {
  test('verification notification for ' + label, () => {
    const events = [];
    const toast = Object.fromEntries(['success','info','error'].map(k => [k, v => events.push([k, v])]));
    notifyVerification(toast, key => key, result);
    assert.deepEqual(events, [[level, 'integrations.' + key]]);
  });
}

test('QR onboarding respects the configured WhatsApp transport', () => {
  for (const kind of ['baileys', 'go_whatsapp', 'wa_gateway']) {
    assert.equal(usesGateway({provider:'whatsapp', config:{whatsapp_provider:kind}}), true);
  }
  assert.equal(usesGateway({provider:'whatsapp', config:{whatsapp_provider:'business_api'},
    extra_data:{provider:'baileys'}}), false);
  assert.equal(usesGateway({provider:'instagram', extra_data:{provider:'baileys'}}), false);
  assert.equal(connectionError(k => k, new Error('integration_verification_superseded')),
    'integrations.integration_verification_superseded');
});
