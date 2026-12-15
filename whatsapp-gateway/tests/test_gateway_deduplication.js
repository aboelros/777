// Automated Test Suite for WhatsApp Gateway Deduplication, Durability & Crash Recovery
// Node.js built-in test runner (node --test)

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const { DeduplicationStore, DeduplicationError } = require('../src/deduplication');

const TEST_DATA_DIR = path.join(__dirname, '..', 'tmp_test_data');
const TEST_JOURNAL = path.join(TEST_DATA_DIR, 'test_journal.json');

function cleanup() {
    try {
        if (fs.existsSync(`${TEST_JOURNAL}.tmp`)) fs.unlinkSync(`${TEST_JOURNAL}.tmp`);
        if (fs.existsSync(TEST_JOURNAL)) fs.unlinkSync(TEST_JOURNAL);
        if (fs.existsSync(TEST_DATA_DIR)) fs.rmdirSync(TEST_DATA_DIR);
    } catch (e) {
        // Ignore
    }
}

test('1. Normal dispatch claim, execution, and completion', async () => {
    cleanup();
    const store = new DeduplicationStore({ dataDir: TEST_DATA_DIR, journalFile: TEST_JOURNAL });
    const dispatchId = 'disp-test-001';

    const claim = await store.claimDispatch(dispatchId, 'sess-1', 60);
    assert.equal(claim.claimed, true);
    assert.equal(claim.record.status, 'IN_PROGRESS');

    await store.completeDispatch(dispatchId, 'WAP-MSG-999', { status: 'sent', id: 'WAP-MSG-999' });
    const record = store.getDispatch(dispatchId);
    assert.equal(record.status, 'SENT');
    assert.equal(record.providerMessageId, 'WAP-MSG-999');
    cleanup();
});

test('2. Duplicate dispatch returns cached response without second send', async () => {
    cleanup();
    const store = new DeduplicationStore({ dataDir: TEST_DATA_DIR, journalFile: TEST_JOURNAL });
    const dispatchId = 'disp-test-002';

    await store.claimDispatch(dispatchId, 'sess-1', 60);
    await store.completeDispatch(dispatchId, 'WAP-MSG-888', { id: 'WAP-MSG-888' });

    const secondClaim = await store.claimDispatch(dispatchId, 'sess-1', 60);
    assert.equal(secondClaim.claimed, false);
    assert.equal(secondClaim.deduplicated, true);
    assert.equal(secondClaim.providerMessageId, 'WAP-MSG-888');
    cleanup();
});

test('3. Concurrent duplicate Gateway requests rejected while lease active', async () => {
    cleanup();
    const store = new DeduplicationStore({ dataDir: TEST_DATA_DIR, journalFile: TEST_JOURNAL });
    const dispatchId = 'disp-test-003';

    const claim1 = await store.claimDispatch(dispatchId, 'sess-1', 60);
    assert.equal(claim1.claimed, true);

    const claim2 = await store.claimDispatch(dispatchId, 'sess-1', 60);
    assert.equal(claim2.claimed, false);
    assert.equal(claim2.inProgress, true);
    cleanup();
});

test('4. Expired lease is safely reclaimed after timeout', async () => {
    cleanup();
    const store = new DeduplicationStore({ dataDir: TEST_DATA_DIR, journalFile: TEST_JOURNAL });
    const dispatchId = 'disp-test-004';

    await store.claimDispatch(dispatchId, 'sess-1', 0);
    await new Promise((r) => setTimeout(r, 15));

    const reclaim = await store.claimDispatch(dispatchId, 'sess-1', 60);
    assert.equal(reclaim.claimed, true);
    assert.equal(reclaim.reclaimed, true);
    cleanup();
});

test('5. Gateway container recreation preserves deduplication journal on mounted volume', async () => {
    cleanup();
    const dispatchId = 'disp-test-005';

    const gateway1 = new DeduplicationStore({ dataDir: TEST_DATA_DIR, journalFile: TEST_JOURNAL });
    await gateway1.claimDispatch(dispatchId, 'sess-1', 60);
    await gateway1.completeDispatch(dispatchId, 'WAP-MSG-PERSIST', { id: 'WAP-MSG-PERSIST' });

    // Simulate container recreation mounting same /app/data volume
    const gateway2 = new DeduplicationStore({ dataDir: TEST_DATA_DIR, journalFile: TEST_JOURNAL });
    const duplicateClaim = await gateway2.claimDispatch(dispatchId, 'sess-1', 60);

    assert.equal(duplicateClaim.claimed, false);
    assert.equal(duplicateClaim.deduplicated, true);
    assert.equal(duplicateClaim.providerMessageId, 'WAP-MSG-PERSIST');
    cleanup();
});

test('6. Gateway crash while IN_PROGRESS transitions to UNCERTAIN on restart (blocks blind resend)', async () => {
    cleanup();
    const dispatchId = 'disp-test-006';

    const gateway1 = new DeduplicationStore({ dataDir: TEST_DATA_DIR, journalFile: TEST_JOURNAL });
    await gateway1.claimDispatch(dispatchId, 'sess-1', 60);
    // Simulate crash before completeDispatch: journal on disk has IN_PROGRESS

    const gateway2 = new DeduplicationStore({ dataDir: TEST_DATA_DIR, journalFile: TEST_JOURNAL });
    const rec = gateway2.getDispatch(dispatchId);
    assert.equal(rec.status, 'UNCERTAIN');

    const retryClaim = await gateway2.claimDispatch(dispatchId, 'sess-1', 60);
    assert.equal(retryClaim.claimed, false);
    assert.equal(retryClaim.uncertain, true);
    cleanup();
});

test('7. Corrupted journal startup fails closed and never silently resets to empty', async () => {
    cleanup();
    fs.mkdirSync(TEST_DATA_DIR, { recursive: true });
    fs.writeFileSync(TEST_JOURNAL, '{"disp-1": {"status": "SENT", truncated...', 'utf8');

    const store = new DeduplicationStore({ dataDir: TEST_DATA_DIR, journalFile: TEST_JOURNAL });
    assert.equal(store.corrupted, true);
    assert.equal(store.initialized, false);

    await assert.rejects(
        () => store.claimDispatch('disp-new', 'sess-1', 60),
        (err) => err instanceof DeduplicationError && err.code === 'JOURNAL_CORRUPTED'
    );
    cleanup();
});

test('8. Disk write failure fails closed and rolls back in-memory state', async () => {
    cleanup();
    const store = new DeduplicationStore({ dataDir: TEST_DATA_DIR, journalFile: TEST_JOURNAL });
    const dispatchId = 'disp-disk-fail';

    const origRename = fs.renameSync;
    fs.renameSync = () => {
        const err = new Error('ENOSPC: no space left on device');
        err.code = 'ENOSPC';
        throw err;
    };

    try {
        await assert.rejects(
            () => store.claimDispatch(dispatchId, 'sess-1', 60),
            (err) => err instanceof DeduplicationError && err.code === 'ENOSPC'
        );
        // Verify in-memory state was rolled back
        assert.equal(store.getDispatch(dispatchId), null);
    } finally {
        fs.renameSync = origRename;
        cleanup();
    }
});

test('9. Bounded retention prunes old terminal SENT entries but preserves UNCERTAIN entries', async () => {
    cleanup();
    const store = new DeduplicationStore({
        dataDir: TEST_DATA_DIR,
        journalFile: TEST_JOURNAL,
        retentionMs: 50,
        maxEntries: 100
    });

    await store.claimDispatch('disp-old-sent', 'sess-1', 60);
    await store.completeDispatch('disp-old-sent', 'WAP-OLD', {});
    await store.claimDispatch('disp-old-uncertain', 'sess-1', 60);
    await store.failDispatch('disp-old-uncertain', 'timeout', true);

    await new Promise((r) => setTimeout(r, 70));

    // Trigger persistence & pruning via a new dispatch
    await store.claimDispatch('disp-fresh', 'sess-1', 60);

    assert.equal(store.getDispatch('disp-old-sent'), null, 'Expired terminal SENT entry pruned');
    assert.equal(store.getDispatch('disp-old-uncertain').status, 'UNCERTAIN', 'UNCERTAIN entry must never be pruned');
    cleanup();
});

test('10. Gateway rejects stale fencing token when newer token was already observed', async () => {
    cleanup();
    const store = new DeduplicationStore({ dataDir: TEST_DATA_DIR, journalFile: TEST_JOURNAL });
    const dispatchId = 'disp-fence-10';

    // Newer worker (fencingToken=2) claims first (e.g. failed or expired)
    const c1 = await store.claimDispatch(dispatchId, 'sess-1', 60, 2);
    assert.equal(c1.claimed, true);
    await store.failDispatch(dispatchId, 'transient_error', false);

    // Delayed stale worker (fencingToken=1) arrives
    const cStale = await store.claimDispatch(dispatchId, 'sess-1', 60, 1);
    assert.equal(cStale.claimed, false);
    assert.equal(cStale.staleFencingToken, true);
    assert.equal(cStale.highestFencingToken, 2);
    cleanup();
});

test('11. HMAC dispatch auth rejects expired, tampered, and mismatched tokens', async () => {
    const crypto = require('crypto');
    const { verifyDispatchAuthToken } = require('../src/dispatchAuth');
    const origSecret = process.env.INTERNAL_GATEWAY_SECRET;
    process.env.INTERNAL_GATEWAY_SECRET = 'test-hmac-secret-very-strong-32chars!';

    try {
        const makeToken = (payload, secret = process.env.INTERNAL_GATEWAY_SECRET) => {
            const b64 = Buffer.from(JSON.stringify(payload)).toString('base64url');
            const sig = crypto.createHmac('sha256', secret).update(b64).digest('hex');
            return `${b64}.${sig}`;
        };

        const now = Date.now();
        // Valid
        const okTok = makeToken({
            project_id: 'p1', message_id: 'm1', dispatch_id: 'disp:p1:m1',
            fencing_token: 1, lease_expires_at: now + 60000
        });
        assert.equal(verifyDispatchAuthToken(okTok, 'disp:p1:m1', now).valid, true);

        // Expired (delayed stale request before Gateway observed newer token)
        const expTok = makeToken({
            project_id: 'p1', message_id: 'm1', dispatch_id: 'disp:p1:m1',
            fencing_token: 1, lease_expires_at: now - 1000
        });
        const expRes = verifyDispatchAuthToken(expTok, 'disp:p1:m1', now);
        assert.equal(expRes.valid, false);
        assert.equal(expRes.code, 'DISPATCH_AUTH_EXPIRED');

        // Invalid signature
        const badSigTok = makeToken({
            project_id: 'p1', message_id: 'm1', dispatch_id: 'disp:p1:m1',
            fencing_token: 1, lease_expires_at: now + 60000
        }, 'wrong-secret');
        assert.equal(verifyDispatchAuthToken(badSigTok, 'disp:p1:m1', now).code, 'INVALID_DISPATCH_SIGNATURE');

        // Dispatch ID mismatch
        assert.equal(verifyDispatchAuthToken(okTok, 'disp:p1:other', now).code, 'DISPATCH_ID_MISMATCH');
    } finally {
        if (origSecret === undefined) delete process.env.INTERNAL_GATEWAY_SECRET;
        else process.env.INTERNAL_GATEWAY_SECRET = origSecret;
    }
});

test('12. Gateway restart preserves existing UNCERTAIN dispatch and blocks blind resend', async () => {
    cleanup();
    const dispatchId = 'disp-uncertain-restart';
    const gw1 = new DeduplicationStore({ dataDir: TEST_DATA_DIR, journalFile: TEST_JOURNAL });
    await gw1.claimDispatch(dispatchId, 'sess-1', 60, 1);
    await gw1.failDispatch(dispatchId, 'provider_timeout', true);

    const gw2 = new DeduplicationStore({ dataDir: TEST_DATA_DIR, journalFile: TEST_JOURNAL });
    const rec = gw2.getDispatch(dispatchId);
    assert.equal(rec.status, 'UNCERTAIN');

    const retry = await gw2.claimDispatch(dispatchId, 'sess-1', 60, 2);
    assert.equal(retry.claimed, false);
    assert.equal(retry.uncertain, true);
    cleanup();
});

test('13. Empty or newly initialized journal reports journalContinuityVerified=false until established', async () => {
    cleanup();
    // Brand-new / empty volume: journalContinuityVerified must be false (404 cannot be authoritative)
    const freshGw = new DeduplicationStore({ dataDir: TEST_DATA_DIR, journalFile: TEST_JOURNAL });
    assert.equal(freshGw.journalContinuityVerified, false);

    // After persisting a dispatch, journal becomes established on disk
    await freshGw.claimDispatch('disp-continuity-1', 'sess-1', 60, 1);
    assert.equal(freshGw.journalContinuityVerified, true);

    // After restart from established journal, journalContinuityVerified remains true
    const restartedGw = new DeduplicationStore({ dataDir: TEST_DATA_DIR, journalFile: TEST_JOURNAL });
    assert.equal(restartedGw.journalContinuityVerified, true);
    assert.ok(restartedGw.getDispatch('disp-continuity-1'));
    cleanup();
});
