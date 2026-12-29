import { test } from 'node:test';
import assert from 'node:assert/strict';
import { botTraining } from '../src/services/api/botTraining.js';
import { editableRule, ruleMatches, savePayload } from '../src/features/ai/components/trainingFields.js';

test('edits keep priority zero, inactive state, prior replies and platform scope', () => {
  const original = {
    title: 'Help', instruction: 'Use the size chart', priority: 0, is_active: false, category: 'service',
    active_for_topics: ['sizing'], active_for_platforms: ['whatsapp'],
    examples: ['legacy reply', { customer: 'مقاسي ايه', reply: 'أنهي موديل؟' }],
  };
  const form = editableRule(original);
  assert.deepEqual(savePayload(form), original);
  assert.ok(ruleMatches(original, 'موديل'));
  assert.equal(ruleMatches(original, 'خصم'), false);
  form.examples[0].customer = '  need help  ';
  assert.deepEqual(savePayload(form).examples[0], { customer: 'need help', reply: 'legacy reply' });
});

test('project training includes paused rules and uses separate read-only tests', async t => {
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    calls.push([new URL(url).pathname + new URL(url).search, options.method, options.body && JSON.parse(options.body)]);
    return { ok: true, status: 200, json: async () => ({}) };
  });
  const sample = { channel: 'instagram', message: 'الشحن بكام؟' };
  await botTraining.getInstructions('one');
  await botTraining.preview('one', sample);
  await botTraining.evaluate('two', 'whatsapp');
  await botTraining.retrieve('two', 'توصيل');
  assert.deepEqual(calls, [
    ['/api/v1/bot-training/one/instructions?active_only=false', 'GET', undefined],
    ['/api/v1/bot-training/one/preview', 'POST', sample],
    ['/api/v1/bot-training/two/evaluate', 'POST', { channel: 'whatsapp' }],
    ['/api/v1/projects/two/retrieve', 'POST', { query: 'توصيل', top_k: 5 }],
  ]);
});
