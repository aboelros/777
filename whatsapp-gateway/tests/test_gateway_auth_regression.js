// Test Suite: WhatsApp Gateway Authentication & Fallback-Secret Elimination Regression Tests

const assert = require('assert');
const authMiddleware = require('../src/middleware/auth');
const { isValidSecret, timingSafeCompare } = require('../src/middleware/auth');
const { getCallbackSecret } = require('../src/webhook');

function mockResponse() {
    const res = {
        statusCode: null,
        body: null,
        status(code) {
            this.statusCode = code;
            return this;
        },
        json(data) {
            this.body = data;
            return this;
        }
    };
    return res;
}

async function runAuthRegressionTests() {
    console.log('--- RUNNING TEST SUITE: GATEWAY AUTHENTICATION & SECRET CONTAINMENT (10/10) ---');

    const originalEnv = { ...process.env };

    try {
        // 1. Rejection of hardcoded fallback secret
        console.log('[1/10] Testing rejection of hardcoded fallback secret in isValidSecret...');
        assert.strictEqual(isValidSecret('automio_gateway_internal_secret_2026'), false);
        assert.strictEqual(isValidSecret('AUTOMIO_GATEWAY_INTERNAL_SECRET_2026'), false);
        console.log('   ✓ Hardcoded fallback secret strictly rejected');

        // 2. Rejection of weak / placeholder / short secrets
        console.log('[2/10] Testing rejection of weak and placeholder secrets...');
        assert.strictEqual(isValidSecret('test'), false);
        assert.strictEqual(isValidSecret('development'), false);
        assert.strictEqual(isValidSecret('changeme'), false);
        assert.strictEqual(isValidSecret('secret'), false);
        assert.strictEqual(isValidSecret('123456'), false);
        assert.strictEqual(isValidSecret('short_key_123'), false); // < 16 chars
        assert.strictEqual(isValidSecret(''), false);
        assert.strictEqual(isValidSecret(null), false);
        console.log('   ✓ Weak and placeholder secrets rejected');

        // 3. Acceptance of strong valid secrets
        console.log('[3/10] Testing acceptance of strong secrets...');
        const strongKey = 'sk_live_prod_whatsapp_gateway_secret_key_9999';
        assert.strictEqual(isValidSecret(strongKey), true);
        console.log('   ✓ Strong secrets accepted');

        // 4. Fail-closed when no secrets configured in environment
        console.log('[4/10] Testing fail-closed behavior when environment has no secrets...');
        delete process.env.API_KEY;
        delete process.env.INTERNAL_SECRET;
        let nextCalled = false;
        const res4 = mockResponse();
        authMiddleware({ headers: {} }, res4, () => { nextCalled = true; });
        assert.strictEqual(nextCalled, false);
        assert.strictEqual(res4.statusCode, 401);
        assert.strictEqual(res4.body.status, 'error');
        console.log('   ✓ Unconfigured gateway fails closed with 401');

        // 5. Hardcoded fallback header rejected even if submitted by caller
        console.log('[5/10] Testing rejection when caller submits hardcoded fallback secret...');
        process.env.API_KEY = strongKey;
        process.env.INTERNAL_SECRET = strongKey;
        const res5 = mockResponse();
        nextCalled = false;
        authMiddleware({ headers: { 'x-internal-secret': 'automio_gateway_internal_secret_2026' } }, res5, () => { nextCalled = true; });
        assert.strictEqual(nextCalled, false);
        assert.strictEqual(res5.statusCode, 401);
        console.log('   ✓ Callers presenting hardcoded fallback secret rejected with 401');

        // 6. Missing credentials rejected with 401
        console.log('[6/10] Testing rejection when credentials header is missing...');
        const res6 = mockResponse();
        nextCalled = false;
        authMiddleware({ headers: {} }, res6, () => { nextCalled = true; });
        assert.strictEqual(nextCalled, false);
        assert.strictEqual(res6.statusCode, 401);
        console.log('   ✓ Missing credentials rejected with 401');

        // 7. Invalid credentials rejected with 401
        console.log('[7/10] Testing rejection of invalid bearer token...');
        const res7 = mockResponse();
        nextCalled = false;
        authMiddleware({ headers: { 'authorization': 'Bearer wrong_key_provided_by_attacker_123' } }, res7, () => { nextCalled = true; });
        assert.strictEqual(nextCalled, false);
        assert.strictEqual(res7.statusCode, 401);
        console.log('   ✓ Invalid credentials rejected with 401');

        // 8. Valid API_KEY accepted via Bearer header
        console.log('[8/10] Testing acceptance of valid API_KEY...');
        const res8 = mockResponse();
        nextCalled = false;
        authMiddleware({ headers: { 'authorization': `Bearer ${strongKey}` } }, res8, () => { nextCalled = true; });
        assert.strictEqual(nextCalled, true);
        console.log('   ✓ Valid API_KEY accepted');

        // 9. Valid INTERNAL_SECRET accepted via x-internal-secret header
        console.log('[9/10] Testing acceptance of valid INTERNAL_SECRET...');
        const strongInternal = 'internal_secret_token_at_least_32_chars_long';
        process.env.INTERNAL_SECRET = strongInternal;
        const res9 = mockResponse();
        nextCalled = false;
        authMiddleware({ headers: { 'x-internal-secret': strongInternal } }, res9, () => { nextCalled = true; });
        assert.strictEqual(nextCalled, true);
        console.log('   ✓ Valid INTERNAL_SECRET accepted');

        // 10. getCallbackSecret rejects hardcoded fallback and weak secrets
        console.log('[10/10] Testing webhook getCallbackSecret elimination of fallback...');
        delete process.env.CALLBACK_SECRET;
        delete process.env.INTERNAL_SECRET;
        assert.strictEqual(getCallbackSecret('automio_gateway_internal_secret_2026'), null);
        assert.strictEqual(getCallbackSecret('short'), null);
        assert.strictEqual(getCallbackSecret(null), null);
        process.env.CALLBACK_SECRET = 'automio_gateway_internal_secret_2026';
        assert.strictEqual(getCallbackSecret(), null);
        process.env.CALLBACK_SECRET = strongInternal;
        assert.strictEqual(getCallbackSecret(), strongInternal);
        console.log('   ✓ Webhook secret generation strictly rejects fallback');

        console.log('\n--- ALL 10 GATEWAY AUTH REGRESSION TESTS PASSED ---\n');
    } finally {
        process.env = originalEnv;
    }
}

if (require.main === module) {
    runAuthRegressionTests().catch((err) => {
        console.error('Test suite failed:', err);
        process.exit(1);
    });
}

module.exports = { runAuthRegressionTests };
