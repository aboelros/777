const assert = require('assert');
const { EXPECTED_SCHEMA, SchemaValidationError, runMigrations } = require('../src/db/migrate');

function makeMockClient(rows) {
    const queries = [];
    return {
        queries,
        query: async (sql) => {
            queries.push(sql);
            assert(!/CREATE\s+TABLE|ALTER\s+TABLE|GRANT\s+/i.test(sql), 'Runtime startup must never execute DDL or GRANT');
            return { rows };
        },
        release: () => {}
    };
}

async function runGatewayMigrationTests() {
    console.log('\n--- RUNNING TEST SUITE: GATEWAY SCHEMA VERIFICATION ---');

    // 1. Compatible schema -> skips DDL and succeeds
    const fullRows = [];
    for (const [table, cols] of Object.entries(EXPECTED_SCHEMA)) {
        for (const col of cols) fullRows.push({ table_name: table, column_name: col });
    }
    const okClient = makeMockClient(fullRows);
    const okRes = await runMigrations({ client: okClient });
    assert.strictEqual(okRes.skippedDdl, true);
    assert.strictEqual(okRes.status, 'verified');
    assert.strictEqual(okClient.queries.length, 1);
    console.log('   ✓ Compatible schema skips DDL and passes');

    // 2. Missing table -> fails closed
    const onlySessions = fullRows.filter((r) => r.table_name === 'whatsapp_gateway_sessions');
    await assert.rejects(
        () => runMigrations({ client: makeMockClient(onlySessions) }),
        (err) => err instanceof SchemaValidationError && err.details.missingTables.includes('whatsapp_gateway_keys')
    );
    console.log('   ✓ Missing table fails closed with SchemaValidationError');

    // 3. Incompatible schema (missing column) -> fails closed
    const missingCol = fullRows.filter((r) => !(r.table_name === 'whatsapp_gateway_sessions' && r.column_name === 'auth_valid'));
    await assert.rejects(
        () => runMigrations({ client: makeMockClient(missingCol) }),
        (err) => err instanceof SchemaValidationError && err.details.missingColumns.whatsapp_gateway_sessions.includes('auth_valid')
    );
    console.log('   ✓ Incompatible schema fails closed with missing column details');
}

runGatewayMigrationTests().catch((err) => {
    console.error(err);
    process.exit(1);
});
