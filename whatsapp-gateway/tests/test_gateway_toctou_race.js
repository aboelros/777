const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');

const { DeduplicationStore } = require('../src/deduplication');
const { verifyDispatchAuthToken } = require('../src/dispatchAuth');

const TEST_DIR = path.join(__dirname, '..', 'tmp_toctou_test');
const TEST_JOURNAL = path.join(TEST_DIR, 'dedup_journal.json');

function cleanup() {
    if (fs.existsSync(TEST_DIR)) {
        fs.rmSync(TEST_DIR, { recursive: true, force: true });
    }
}

function makeAuth(dispatchId, fencingToken, leaseExpiresAtMs, secret) {
    const b64 = Buffer.from(JSON.stringify({
        project_id: 'proj-1',
        message_id: 'msg-1',
        dispatch_id: dispatchId,
        fencing_token: fencingToken,
        lease_expires_at: leaseExpiresAtMs,
    })).toString('base64url');
    const sig = crypto.createHmac('sha256', secret).update(b64).digest('hex');
    return `${b64}.${sig}`;
}

test('TOCTOU-1: Stale token 1 before Gateway observes token 2 vs after token 2 is observed', async () => {
    cleanup();
    const origSecret = process.env.INTERNAL_GATEWAY_SECRET;
    process.env.INTERNAL_GATEWAY_SECRET = 'toctou-test-secret-strong-32-chars!!';

    try {
        const store = new DeduplicationStore({ dataDir: TEST_DIR, journalFile: TEST_JOURNAL });
        const dispatchId = 'disp:proj-1:msg-1';
        const now = Date.now();

        // Scenario A (3): Worker A gets token 1, Worker B gets token 2 in DB, Worker A arrives BEFORE Gateway sees token 2
        // If Worker A's lease_expires_at already elapsed in PG, dispatchAuth rejects it:
        const expiredTok1 = makeAuth(dispatchId, 1, now - 500, process.env.INTERNAL_GATEWAY_SECRET);
        assert.equal(verifyDispatchAuthToken(expiredTok1, dispatchId, now).code, 'DISPATCH_AUTH_EXPIRED');

        // However, if Worker A arrives slightly before lease_expires_at (clock skew) and BEFORE Gateway saw token 2:
        const skewedTok1 = makeAuth(dispatchId, 1, now + 5000, process.env.INTERNAL_GATEWAY_SECRET);
        assert.equal(verifyDispatchAuthToken(skewedTok1, dispatchId, now).valid, true);
        const earlyClaim = await store.claimDispatch(dispatchId, 'sess-1', 60, 1);
        assert.equal(earlyClaim.claimed, true); // Gateway cannot reject token 1 before seeing token 2

        // Scenario B (4): Once Gateway observes token 2 (after lease/fail), stale token 1 is rejected
        await store.failDispatch(dispatchId, 'timeout', false);
        const claim2 = await store.claimDispatch(dispatchId, 'sess-1', 60, 2);
        assert.equal(claim2.claimed, true);
        await store.failDispatch(dispatchId, 'retryable', false);
        const staleAfter2 = await store.claimDispatch(dispatchId, 'sess-1', 60, 1);
        assert.equal(staleAfter2.claimed, false);
        assert.equal(staleAfter2.staleFencingToken, true);
        assert.equal(staleAfter2.highestFencingToken, 2);
    } finally {
        if (origSecret === undefined) delete process.env.INTERNAL_GATEWAY_SECRET;
        else process.env.INTERNAL_GATEWAY_SECRET = origSecret;
        cleanup();
    }
});

test('TOCTOU-2: Concurrent workers racing on same dispatchId yield single winner', async () => {
    cleanup();
    const store = new DeduplicationStore({ dataDir: TEST_DIR, journalFile: TEST_JOURNAL });
    const [r1, r2] = await Promise.all([
        store.claimDispatch('disp-race', 'sess-1', 60, 1),
        store.claimDispatch('disp-race', 'sess-1', 60, 1),
    ]);
    assert.equal(r1.claimed, true);
    assert.equal(r2.claimed, false);
    assert.equal(r2.inProgress, true);
    cleanup();
});

test('TOCTOU-3: Gateway restart during IN_PROGRESS transitions to UNCERTAIN and blocks resend', async () => {
    cleanup();
    const store1 = new DeduplicationStore({ dataDir: TEST_DIR, journalFile: TEST_JOURNAL });
    await store1.claimDispatch('disp-crash', 'sess-1', 60, 1);

    const store2 = new DeduplicationStore({ dataDir: TEST_DIR, journalFile: TEST_JOURNAL });
    const rec = store2.getDispatch('disp-crash');
    assert.equal(rec.status, 'UNCERTAIN');

    const resend = await store2.claimDispatch('disp-crash', 'sess-1', 60, 2);
    assert.equal(resend.claimed, false);
    assert.equal(resend.uncertain, true);
    cleanup();
});
