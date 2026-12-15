// Read-only schema verification on Gateway boot (no runtime DDL under least-privilege role).

const { getClient } = require('./pool');
const pino = require('pino');

const logger = pino({ level: process.env.LOG_LEVEL || 'info' });

const EXPECTED_SCHEMA = {
    whatsapp_gateway_sessions: [
        'id',
        'integration_id',
        'project_id',
        'credentials_encrypted',
        'session_status',
        'auth_valid',
        'phone_number',
        'platform',
        'version',
        'last_connected_at',
        'last_disconnected_at',
        'created_at',
        'updated_at'
    ],
    whatsapp_gateway_keys: [
        'id',
        'session_id',
        'integration_id',
        'key_type',
        'key_id',
        'key_data_encrypted',
        'key_version',
        'created_at',
        'updated_at'
    ]
};

class SchemaValidationError extends Error {
    constructor(message, details = {}) {
        super(message);
        this.name = 'SchemaValidationError';
        this.code = 'GATEWAY_SCHEMA_MISMATCH';
        this.details = details;
    }
}

async function verifyGatewaySchema(client) {
    const res = await client.query(
        `SELECT table_name, column_name
         FROM information_schema.columns
         WHERE table_schema = 'public'
           AND table_name IN ('whatsapp_gateway_sessions', 'whatsapp_gateway_keys')`
    );

    const found = new Map();
    for (const row of res.rows || []) {
        if (!found.has(row.table_name)) found.set(row.table_name, new Set());
        found.get(row.table_name).add(row.column_name);
    }

    const missingTables = [];
    const missingColumns = {};
    for (const [table, cols] of Object.entries(EXPECTED_SCHEMA)) {
        if (!found.has(table)) {
            missingTables.push(table);
            continue;
        }
        const presentCols = found.get(table);
        const missing = cols.filter((c) => !presentCols.has(c));
        if (missing.length > 0) {
            missingColumns[table] = missing;
        }
    }

    if (missingTables.length > 0 || Object.keys(missingColumns).length > 0) {
        throw new SchemaValidationError(
            'WhatsApp gateway schema verification failed; run DDL migrations with a dedicated migration role before starting Gateway.',
            { missingTables, missingColumns }
        );
    }
    return true;
}

async function runMigrations(options = {}) {
    const client = options.client || (await getClient());
    const ownsClient = !options.client;
    try {
        await verifyGatewaySchema(client);
        logger.info('WhatsApp gateway schema verified; skipping runtime DDL');
        return { status: 'verified', skippedDdl: true };
    } catch (err) {
        logger.error({ error: err.message, code: err.code, details: err.details }, 'WhatsApp gateway schema check failed');
        throw err;
    } finally {
        if (ownsClient && typeof client.release === 'function') {
            client.release();
        }
    }
}

module.exports = {
    EXPECTED_SCHEMA,
    SchemaValidationError,
    verifyGatewaySchema,
    runMigrations
};
