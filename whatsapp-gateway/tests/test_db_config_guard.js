// Focused tests for environment-aware WhatsApp Gateway DB guard (PROD-RELEASE-004)

const assert = require('assert');
const {
    PROD_PROJECT_REF,
    PILOT_PROJECT_REF,
    GatewaySecurityError,
    validateGatewayDatabaseUrl,
} = require('../src/db/config');

const prodUrl = `postgresql://automio_app.ccejhzadokkjssjiwmxt:pw@aws-1-eu-north-1.pooler.supabase.com:5432/postgres`;
const pilotUrl = `postgresql://automio_app.cigkoowywstooxwonvdk:pw@aws-1-eu-north-1.pooler.supabase.com:5432/postgres`;
const unknownUrl = `postgresql://automio_app.unknownref123456:pw@aws-1-eu-north-1.pooler.supabase.com:5432/postgres`;

// 1. ENVIRONMENT=production permits only PROD_PROJECT_REF
assert.strictEqual(
    validateGatewayDatabaseUrl(prodUrl, { ENVIRONMENT: 'production' }),
    prodUrl
);
assert.throws(
    () => validateGatewayDatabaseUrl(pilotUrl, { ENVIRONMENT: 'production' }),
    GatewaySecurityError
);
assert.throws(
    () => validateGatewayDatabaseUrl(unknownUrl, { ENVIRONMENT: 'production' }),
    GatewaySecurityError
);

// 2. ENVIRONMENT=staging or pilot permits only PILOT_PROJECT_REF
assert.strictEqual(
    validateGatewayDatabaseUrl(pilotUrl, { ENVIRONMENT: 'staging' }),
    pilotUrl
);
assert.strictEqual(
    validateGatewayDatabaseUrl(pilotUrl, { ENVIRONMENT: 'pilot' }),
    pilotUrl
);
assert.throws(
    () => validateGatewayDatabaseUrl(prodUrl, { ENVIRONMENT: 'staging' }),
    GatewaySecurityError
);
assert.throws(
    () => validateGatewayDatabaseUrl(prodUrl, { ENVIRONMENT: 'pilot' }),
    GatewaySecurityError
);
assert.throws(
    () => validateGatewayDatabaseUrl(unknownUrl, { ENVIRONMENT: 'staging' }),
    GatewaySecurityError
);

// 3. Development/unset still rejects PROD_PROJECT_REF
assert.throws(
    () => validateGatewayDatabaseUrl(prodUrl, {}),
    GatewaySecurityError
);
assert.strictEqual(
    validateGatewayDatabaseUrl(pilotUrl, {}),
    pilotUrl
);

console.log('ALL GATEWAY DB GUARD TESTS PASSED (PROD=' + PROD_PROJECT_REF + ', PILOT=' + PILOT_PROJECT_REF + ')');
