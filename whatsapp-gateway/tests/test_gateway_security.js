// Test Suite: WhatsApp Gateway Fail-Closed Database Configuration & Security

const assert = require('assert');
const {
    validateGatewayDatabaseUrl,
    sanitizeConnectionString,
    PRIMARY_CONFIG_VAR,
    PROD_PROJECT_REF,
    PROD_POOLER_HOST,
    PILOT_PROJECT_REF,
    GatewayConfigError,
    GatewaySecurityError
} = require('../src/db/config');
const { getPool, closePool, resetPool } = require('../src/db/pool');

async function runGatewaySecurityTests() {
    console.log('--- RUNNING TEST SUITE: GATEWAY FAIL-CLOSED SECURITY (10/10) ---');

    // 1. Missing database URL -> startup rejected
    console.log('[1/10] Testing missing database URL rejection...');
    assert.throws(
        () => validateGatewayDatabaseUrl(undefined, {}),
        (err) => err instanceof GatewayConfigError && err.message.includes(`Missing required environment variable: ${PRIMARY_CONFIG_VAR}`),
        'Must reject when WA_GATEWAY_DATABASE_URL is missing'
    );
    console.log('   ✓ Missing database URL rejected fail-closed');

    // 2. Empty database URL -> startup rejected
    console.log('[2/10] Testing empty database URL rejection...');
    assert.throws(
        () => validateGatewayDatabaseUrl('   ', {}),
        (err) => err instanceof GatewayConfigError && err.message.includes(`Empty environment variable: ${PRIMARY_CONFIG_VAR}`),
        'Must reject whitespace-only database URL'
    );
    console.log('   ✓ Empty database URL rejected fail-closed');

    // 3. Production Supabase URL -> startup rejected
    console.log('[3/10] Testing production Supabase URL rejection...');
    const prodDirectUrl = `postgresql://postgres:secret-pass@db.${PROD_PROJECT_REF}.supabase.co:5432/postgres`;
    assert.throws(
        () => validateGatewayDatabaseUrl(prodDirectUrl, {}),
        (err) => err instanceof GatewaySecurityError && err.message.includes(PROD_PROJECT_REF),
        'Must reject production Supabase reference ccejhzadokkjssjiwmxt'
    );
    console.log('   ✓ Production project reference strictly rejected');

    // 4. Production pooler target & missing tenant prefix -> startup rejected
    console.log('[4/10] Testing production pooler target & tenant validation...');
    const prodPoolerUrl = `postgresql://postgres.${PROD_PROJECT_REF}:secret-pass@${PROD_POOLER_HOST}:6543/postgres`;
    assert.throws(
        () => validateGatewayDatabaseUrl(prodPoolerUrl, {}),
        (err) => err instanceof GatewaySecurityError && err.message.includes(PROD_PROJECT_REF),
        'Must reject production pooler connection targeting ccejhzadokkjssjiwmxt'
    );
    // Missing tenant prefix on pooler host
    const badPoolerUrl = `postgresql://postgres:secret-pass@${PROD_POOLER_HOST}:6543/postgres`;
    assert.throws(
        () => validateGatewayDatabaseUrl(badPoolerUrl, {}),
        (err) => err instanceof GatewayConfigError && err.message.includes('tenant project identifier'),
        'Must reject pooler connection without tenant project identifier'
    );
    console.log('   ✓ Production pooler tenant strictly rejected and tenant prefix enforced');

    // 5. Valid Pilot URL & Shared Regional Pooler -> accepted
    console.log('[5/10] Testing valid Pilot and shared regional pooler URLs...');
    // Pilot on central pooler
    const pilotCentral = `postgresql://postgres.${PILOT_PROJECT_REF}:dummy-pass@aws-0-eu-central-1.pooler.supabase.com:6543/postgres`;
    const valCentral = validateGatewayDatabaseUrl(pilotCentral, { [PRIMARY_CONFIG_VAR]: pilotCentral, PILOT_SUPABASE_REF: PILOT_PROJECT_REF });
    assert.strictEqual(valCentral, pilotCentral, 'Pilot central pooler URL must be accepted');

    // Non-production project on shared regional pooler host (eu-north-1)
    const otherRegional = `postgresql://postgres.other_tenant_123:dummy-pass@${PROD_POOLER_HOST}:6543/postgres`;
    const valRegional = validateGatewayDatabaseUrl(otherRegional, { [PRIMARY_CONFIG_VAR]: otherRegional });
    assert.strictEqual(valRegional, otherRegional, 'Different project on shared regional pooler host must NOT be rejected');

    // Local test database
    const localUrl = 'postgresql://postgres:dummy@localhost:5433/automio_wa_gateway_test';
    const valLocal = validateGatewayDatabaseUrl(localUrl, { [PRIMARY_CONFIG_VAR]: localUrl });
    assert.strictEqual(valLocal, localUrl, 'Local test URL must be accepted');
    console.log('   ✓ Valid Pilot, shared regional pooler, and local URLs accepted');

    // 6. Malformed URL -> startup rejected
    console.log('[6/10] Testing malformed database URL rejection...');
    const invalidUrls = ['not_a_valid_url', 'http://localhost:5432/db', 'ftp://user:pass@host/db'];
    for (const bad of invalidUrls) {
        assert.throws(
            () => validateGatewayDatabaseUrl(bad, {}),
            (err) => err instanceof GatewayConfigError,
            `Must reject malformed URL: ${bad}`
        );
    }
    console.log('   ✓ Malformed URLs rejected');

    // 7. No fallback when primary variable is missing
    console.log('[7/10] Testing no fallback when primary variable is missing...');
    const mockEnvMissing = {
        DATABASE_URL: 'postgresql://postgres:dummy@localhost:5432/fallback_dev',
        APP_DATABASE_URL: 'postgresql://postgres:dummy@localhost:5432/fallback_app',
        SUPABASE_DATABASE_URL: 'postgresql://postgres:dummy@localhost:5432/fallback_supa'
    };
    assert.throws(
        () => validateGatewayDatabaseUrl(undefined, mockEnvMissing),
        (err) => err instanceof GatewayConfigError && err.message.includes(PRIMARY_CONFIG_VAR),
        'Must not fall back to DATABASE_URL or APP_DATABASE_URL when primary variable is missing'
    );
    console.log('   ✓ Zero fallback when primary variable is missing');

    // 8. No fallback when primary variable is empty
    console.log('[8/10] Testing no fallback when primary variable is empty...');
    const mockEnvEmpty = {
        [PRIMARY_CONFIG_VAR]: '',
        DATABASE_URL: 'postgresql://postgres:dummy@localhost:5432/fallback_dev',
        APP_DATABASE_URL: 'postgresql://postgres:dummy@localhost:5432/fallback_app'
    };
    assert.throws(
        () => validateGatewayDatabaseUrl(undefined, mockEnvEmpty),
        (err) => err instanceof GatewayConfigError && err.message.includes(PRIMARY_CONFIG_VAR),
        'Must not fall back when primary variable is empty'
    );
    console.log('   ✓ Zero fallback when primary variable is empty');

    // 9. No secret leakage in validation errors or logs
    console.log('[9/10] Testing credential masking in logs and errors...');
    const sensitivePassword = 'SuperSecretCleartextPassword123!@#';
    const rawSensitiveUrl = `postgresql://appuser:${sensitivePassword}@db.host.internal:5432/appdb`;
    const sanitized = sanitizeConnectionString(rawSensitiveUrl);
    assert(!sanitized.includes(sensitivePassword), 'Sanitized connection string must not leak password');
    assert(sanitized.includes('***'), 'Sanitized connection string must mask password with asterisks');

    // Verify error messages never contain cleartext passwords
    const sensitiveProdUrl = `postgresql://postgres.${PROD_PROJECT_REF}:${sensitivePassword}@aws-0-eu-central-1.pooler.supabase.com:6543/postgres`;
    try {
        validateGatewayDatabaseUrl(sensitiveProdUrl, {});
        assert.fail('Expected error to be thrown');
    } catch (err) {
        assert(!err.message.includes(sensitivePassword), 'Security error must never contain cleartext password');
    }
    console.log('   ✓ Credential masking verified; zero secret leakage');

    // 10. All Gateway DB modules use the same validated configuration
    console.log('[10/10] Testing unified configuration enforcement across pool...');
    resetPool();
    const originalPrimary = process.env[PRIMARY_CONFIG_VAR];
    try {
        delete process.env[PRIMARY_CONFIG_VAR];
        assert.throws(
            () => getPool(),
            (err) => err instanceof GatewayConfigError && err.message.includes(PRIMARY_CONFIG_VAR),
            'getPool() must fail closed when primary configuration is missing'
        );
    } finally {
        if (originalPrimary !== undefined) {
            process.env[PRIMARY_CONFIG_VAR] = originalPrimary;
        } else {
            delete process.env[PRIMARY_CONFIG_VAR];
        }
        resetPool();
    }
    console.log('   ✓ Database pool enforces validated configuration fail-closed');
}

if (require.main === module) {
    runGatewaySecurityTests()
        .then(() => {
            console.log('\nAll 10 Gateway Security Tests Passed Successfully.');
            process.exit(0);
        })
        .catch((err) => {
            console.error('\nTest failure:', err);
            process.exit(1);
        });
}

module.exports = runGatewaySecurityTests;
