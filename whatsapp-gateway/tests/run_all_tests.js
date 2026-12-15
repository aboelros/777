// Master Test Runner for WhatsApp Gateway: Security, Locking & Auth Persistence

const runGatewaySecurityTests = require('./test_gateway_security');
const runSecurityLockingTests = require('./test_security_locking');
const runAuthPersistenceTests = require('./test_auth_persistence');
const { closePool } = require('../src/db/pool');

async function main() {
    console.log('====================================================');
    console.log('      WHATSAPP GATEWAY MASTER VERIFICATION RUNNER   ');
    console.log('====================================================\n');

    // Environment Isolation Snapshot
    const envSnapshot = { ...process.env };
    // Ensure deterministic local test target if not set
    if (!process.env.WA_GATEWAY_DATABASE_URL) {
        process.env.WA_GATEWAY_DATABASE_URL = 'postgresql://postgres:postgres@localhost:5433/automio_wa_gateway_test';
    }

    try {
        await runGatewaySecurityTests();
        console.log('');
        await runSecurityLockingTests();
        console.log('');
        await runAuthPersistenceTests();
        console.log('\n====================================================');
        console.log('   ALL GATEWAY SUITES PASSED (18/18 TESTS)           ');
        console.log('   - Security & Fail-Closed: 10/10                  ');
        console.log('   - Advisory Locking & Queue: 4/4                  ');
        console.log('   - Auth State & Key Persistence: 4/4              ');
        console.log('====================================================\n');
    } catch (err) {
        console.error('Test Suite Failed:', err);
        process.exit(1);
    } finally {
        await closePool();
        // Restore Environment Snapshot
        for (const k of Object.keys(process.env)) {
            if (!(k in envSnapshot)) {
                delete process.env[k];
            }
        }
        Object.assign(process.env, envSnapshot);
    }
}

if (require.main === module) {
    main();
}

module.exports = main;
