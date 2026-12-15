/**
 * Authentication Middleware
 * Strictly enforces authentication across all gateway endpoints.
 * Rejects missing, empty, known fallback, and placeholder credentials.
 * Compares secrets in constant time using SHA-256 digests.
 */

const crypto = require('crypto');

const FORBIDDEN_SECRETS = new Set([
    'automio_gateway_internal_secret_2026',
    'test',
    'development',
    'changeme',
    'secret',
    'password',
    '123456',
    'default',
    'internal'
]);

function isValidSecret(val) {
    if (!val || typeof val !== 'string') return false;
    const trimmed = val.trim();
    if (trimmed.length < 16) return false;
    if (FORBIDDEN_SECRETS.has(trimmed.toLowerCase())) return false;
    return true;
}

function timingSafeCompare(provided, expected) {
    if (!provided || !expected) return false;
    if (typeof provided !== 'string' || typeof expected !== 'string') return false;
    const hashA = crypto.createHash('sha256').update(provided).digest();
    const hashB = crypto.createHash('sha256').update(expected).digest();
    return crypto.timingSafeEqual(hashA, hashB);
}

function authMiddleware(req, res, next) {
    const rawInternal = process.env.INTERNAL_SECRET;
    const rawApiKey = process.env.API_KEY;

    const validInternal = isValidSecret(rawInternal) ? rawInternal.trim() : null;
    const validApiKey = isValidSecret(rawApiKey) ? rawApiKey.trim() : null;

    // Fail closed: if neither secret is validly configured, reject all requests
    if (!validInternal && !validApiKey) {
        return res.status(401).json({
            status: 'error',
            message: 'Unauthorized - Gateway authentication not properly configured'
        });
    }

    // Check X-Internal-Secret header
    const internalHeader = req.headers['x-internal-secret'];
    if (internalHeader && validInternal) {
        if (timingSafeCompare(internalHeader.trim(), validInternal)) {
            return next();
        }
    }

    // Check Authorization / X-API-Key header
    const authHeader = req.headers['authorization'] || req.headers['x-api-key'];
    if (!authHeader) {
        return res.status(401).json({
            status: 'error',
            message: 'Unauthorized - Missing API key or internal secret'
        });
    }

    const token = (authHeader.startsWith('Bearer ') ? authHeader.slice(7) : authHeader).trim();

    if (validApiKey && timingSafeCompare(token, validApiKey)) {
        return next();
    }
    if (validInternal && timingSafeCompare(token, validInternal)) {
        return next();
    }

    return res.status(401).json({
        status: 'error',
        message: 'Unauthorized - Invalid credentials'
    });
}

module.exports = authMiddleware;
module.exports.isValidSecret = isValidSecret;
module.exports.timingSafeCompare = timingSafeCompare;
