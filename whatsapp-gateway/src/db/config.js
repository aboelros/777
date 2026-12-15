// Database Configuration and Fail-Closed Validation for WhatsApp Gateway

const PROD_PROJECT_REF = 'ccejhzadokkjssjiwmxt';
const PROD_POOLER_HOST = 'aws-1-eu-north-1.pooler.supabase.com';
const PILOT_PROJECT_REF = 'cigkoowywstooxwonvdk';
const PRIMARY_CONFIG_VAR = 'WA_GATEWAY_DATABASE_URL';

class GatewayConfigError extends Error {
    constructor(message) {
        super(message);
        this.name = 'GatewayConfigError';
    }
}

class GatewaySecurityError extends Error {
    constructor(message) {
        super(message);
        this.name = 'GatewaySecurityError';
    }
}

/**
 * Sanitizes connection string by replacing passwords with asterisks.
 * Never leaks credentials in logs or error traces.
 */
function sanitizeConnectionString(rawUrl) {
    if (!rawUrl) return '';
    try {
        let norm = String(rawUrl).trim();
        if (norm.startsWith('postgresql+asyncpg://')) {
            norm = norm.replace('postgresql+asyncpg://', 'postgresql://');
        } else if (norm.startsWith('postgres+asyncpg://')) {
            norm = norm.replace('postgres+asyncpg://', 'postgresql://');
        }
        const parsed = new URL(norm);
        if (parsed.password) {
            parsed.password = '***';
        }
        return parsed.toString();
    } catch {
        return String(rawUrl).replace(/:\/\/([^:]+):([^@]+)@/, '://$1:***@');
    }
}

/**
 * Validates Gateway Database URL enforcing strict fail-closed rules:
 * 1. Single explicitly required variable: WA_GATEWAY_DATABASE_URL.
 * 2. Missing or empty URL causes immediate startup failure.
 * 3. Zero fallback to DATABASE_URL, APP_DATABASE_URL, or hardcoded defaults.
 * 4. Rejection of prohibited Production project (ccejhzadokkjssjiwmxt) in direct and pooler mode.
 * 5. Allows shared regional pooler hostnames if the tenant project reference is not production.
 * 6. Protection against secret leakage in error messages.
 */
function validateGatewayDatabaseUrl(rawUrl, env = process.env) {
    const raw = rawUrl !== undefined ? rawUrl : env[PRIMARY_CONFIG_VAR];

    if (raw === undefined || raw === null) {
        throw new GatewayConfigError(
            `Missing required environment variable: ${PRIMARY_CONFIG_VAR}. Gateway cannot start without an explicit database connection URL.`
        );
    }

    const trimmed = String(raw).trim();
    if (!trimmed) {
        throw new GatewayConfigError(
            `Empty environment variable: ${PRIMARY_CONFIG_VAR}. Gateway cannot start without an explicit database connection URL.`
        );
    }

    const envName = String(env.ENVIRONMENT || env.NODE_ENV || '').trim().toLowerCase();
    const isProdEnv = envName === 'production' || envName === 'prod';

    // 1. Proactive check for production project reference when not in production environment
    if (!isProdEnv && trimmed.toLowerCase().includes(PROD_PROJECT_REF.toLowerCase())) {
        throw new GatewaySecurityError(
            `FAIL CLOSED: WhatsApp Gateway database URL targets the prohibited production Supabase project (${PROD_PROJECT_REF}). Startup rejected.`
        );
    }

    // 2. Normalize dialect scheme if present
    let normalized = trimmed;
    if (normalized.startsWith('postgresql+asyncpg://')) {
        normalized = normalized.replace('postgresql+asyncpg://', 'postgresql://');
    } else if (normalized.startsWith('postgres+asyncpg://')) {
        normalized = normalized.replace('postgres+asyncpg://', 'postgresql://');
    }

    // 3. Parse URI and validate protocol and host structure
    let parsed;
    try {
        parsed = new URL(normalized);
    } catch {
        throw new GatewayConfigError(
            `Malformed database connection URL. Must be a valid postgresql:// or postgres:// URI.`
        );
    }

    if (parsed.protocol !== 'postgresql:' && parsed.protocol !== 'postgres:') {
        throw new GatewayConfigError(
            `Invalid protocol '${parsed.protocol}'. Database connection URL must use postgresql: or postgres:.`
        );
    }

    if (!parsed.hostname) {
        throw new GatewayConfigError(
            `Database connection URL missing hostname.`
        );
    }

    // 4. Environment-aware project isolation check
    const username = (parsed.username || '').toLowerCase();
    const hostname = (parsed.hostname || '').toLowerCase();
    const pathname = (parsed.pathname || '').toLowerCase();
    const isSupabasePooler = hostname.includes('.pooler.supabase.com');

    let userProjectRef = '';
    if (isSupabasePooler) {
        if (!username.includes('.')) {
            throw new GatewayConfigError(
                `Supabase pooler connections require a tenant project identifier in username (format: role.project_ref).`
            );
        }
        userProjectRef = username.split('.').slice(1).join('.');
    }

    const matchesRef = (ref) => {
        const lower = ref.toLowerCase();
        return (
            hostname.includes(lower) ||
            username.includes(lower) ||
            pathname.includes(lower) ||
            userProjectRef === lower
        );
    };

    const targetsProd = matchesRef(PROD_PROJECT_REF);
    const targetsPilot = matchesRef(PILOT_PROJECT_REF);
    const isStagingEnv = envName === 'staging' || envName === 'pilot';

    if (isProdEnv) {
        if (targetsPilot || !targetsProd) {
            throw new GatewaySecurityError(
                `FAIL CLOSED: Production WhatsApp Gateway must target only approved Production project (${PROD_PROJECT_REF}). Startup rejected.`
            );
        }
    } else if (isStagingEnv) {
        if (targetsProd || !targetsPilot) {
            throw new GatewaySecurityError(
                `FAIL CLOSED: Staging/Pilot WhatsApp Gateway must target only approved Pilot project (${PILOT_PROJECT_REF}). Startup rejected.`
            );
        }
    } else if (targetsProd) {
        throw new GatewaySecurityError(
            `FAIL CLOSED: WhatsApp Gateway database URL targets the prohibited production Supabase project (${PROD_PROJECT_REF}). Startup rejected.`
        );
    }

    // 5. Validate expected project reference when explicitly configured
    const expectedRef = env.EXPECTED_PROJECT_REF || env.EXPECTED_PILOT_REF || env.PILOT_SUPABASE_REF;
    const isRemoteSupabase = hostname.endsWith('.supabase.co') || isSupabasePooler;

    if (expectedRef && isRemoteSupabase && !matchesRef(expectedRef)) {
        throw new GatewaySecurityError(
            `FAIL CLOSED: Database URL does not match expected project reference (${expectedRef}). Startup rejected.`
        );
    }

    return normalized;
}

module.exports = {
    PROD_PROJECT_REF,
    PROD_POOLER_HOST,
    PILOT_PROJECT_REF,
    PRIMARY_CONFIG_VAR,
    GatewayConfigError,
    GatewaySecurityError,
    sanitizeConnectionString,
    validateGatewayDatabaseUrl
};
