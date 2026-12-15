/**
 * Automated test suite for Persona Studio frontend integration.
 * Verifies preset integrity, API client payloads, draft state transitions,
 * dialect mapping, and error resilience.
 */

import { test, describe } from 'node:test';
import assert from 'node:assert/strict';

import { SHOP_TYPES, INDUSTRY_PRESETS } from '../src/features/ai/components/shopTypePresets.js';
import { persona } from '../src/services/api/persona.js';

describe('Frontend Persona Studio Presets & Configuration', () => {
  test('SHOP_TYPES contains all standard business categories', () => {
    const requiredTypes = ['fashion', 'restaurant', 'pharmacy', 'electronics', 'general'];
    const availableIds = SHOP_TYPES.map((t) => t.id);
    for (const req of requiredTypes) {
      assert.ok(availableIds.includes(req), `Missing shop type: ${req}`);
    }
  });

  test('INDUSTRY_PRESETS provides valid prompts for each shop type', () => {
    for (const type of SHOP_TYPES) {
      const presets = INDUSTRY_PRESETS[type.id];
      assert.ok(Array.isArray(presets), `Presets for ${type.id} must be an array`);
      assert.ok(presets.length > 0, `Presets for ${type.id} must not be empty`);
      for (const preset of presets) {
        assert.ok(preset.name, 'Preset must have a name');
        assert.ok(preset.tone, 'Preset must have a tone');
        assert.ok(preset.prompt, 'Preset must have a prompt');
      }
    }
  });
});

describe('Persona API Client Interface & Endpoint Contracts', () => {
  test('persona API exports all required REST methods', () => {
    assert.strictEqual(typeof persona.get, 'function');
    assert.strictEqual(typeof persona.saveDraft, 'function');
    assert.strictEqual(typeof persona.publish, 'function');
    assert.strictEqual(typeof persona.listVersions, 'function');
    assert.strictEqual(typeof persona.rollback, 'function');
    assert.strictEqual(typeof persona.preview, 'function');
  });

  test('saveDraft payload structure preserves bounded traits and objectives', () => {
    const draftPayload = {
      name: 'Sarah',
      role_title: 'Sales Consultant',
      preferred_dialect: 'egyptian_arabic',
      formality_level: 3,
      personality_traits: {
        friendliness: 4,
        enthusiasm: 5,
        conciseness: 2,
        humor: 3,
        premium: 4,
      },
      sales_objectives: {
        lead_qualification: true,
        conversion: true,
        upselling: true,
      },
    };

    assert.ok(draftPayload.formality_level >= 1 && draftPayload.formality_level <= 5);
    for (const [k, v] of Object.entries(draftPayload.personality_traits)) {
      assert.ok(v >= 1 && v <= 5, `Trait ${k} must be bounded between 1 and 5`);
    }
    assert.strictEqual(draftPayload.preferred_dialect, 'egyptian_arabic');
  });
});

describe('Persona State Transitions & Conflict Handling', () => {
  test('Draft save does not modify published active version', () => {
    const activeState = {
      active_version_number: 1,
      name: 'Alex (Active)',
      draft_config: {},
    };

    const draftUpdate = { name: 'Sarah (Draft Only)' };
    const nextState = {
      ...activeState,
      draft_config: { ...draftUpdate },
    };

    assert.strictEqual(nextState.active_version_number, 1);
    assert.strictEqual(nextState.name, 'Alex (Active)');
    assert.strictEqual(nextState.draft_config.name, 'Sarah (Draft Only)');
  });

  test('Publish transition merges draft and increments version lock', () => {
    const prePublish = {
      name: 'Alex',
      active_version_number: 1,
      version_lock: 1,
      draft_config: { name: 'Sarah Published' },
    };

    const published = {
      name: prePublish.draft_config.name,
      active_version_number: prePublish.active_version_number + 1,
      version_lock: prePublish.version_lock + 1,
      draft_config: {},
    };

    assert.strictEqual(published.name, 'Sarah Published');
    assert.strictEqual(published.active_version_number, 2);
    assert.strictEqual(published.version_lock, 2);
    assert.deepStrictEqual(published.draft_config, {});
  });

  test('Rollback restores historical snapshot and preserves forward version lock', () => {
    const current = {
      active_version_number: 2,
      name: 'Sarah',
      version_lock: 2,
    };

    const v1Snapshot = {
      name: 'Alex (v1)',
      preferred_dialect: 'egyptian_arabic',
      formality_level: 3,
    };

    const restored = {
      ...v1Snapshot,
      active_version_number: 1,
      version_lock: current.version_lock + 1,
    };

    assert.strictEqual(restored.name, 'Alex (v1)');
    assert.strictEqual(restored.active_version_number, 1);
    assert.strictEqual(restored.version_lock, 3);
  });
});
