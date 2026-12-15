// Cryptographic Dispatch Authorization & Fencing Verification for WhatsApp Gateway
// Validates short-lived HMAC-SHA256 tokens bound to project_id, message_id, dispatch_id, fencing_token, and lease_expires_at

const crypto = require('crypto');

function getDispatchSigningSecret() {
    return (
        process.env.INTERNAL_GATEWAY_SECRET ||
        process.env.WHATSAPP_GATEWAY_CALLBACK_SECRET ||
        process.env.API_KEY ||
        ''
    ).trim();
}

function verifyDispatchAuthToken(token, expectedDispatchId, nowMs = Date.now()) {
    if (!token || typeof token !== 'string') {
        return { valid: false, code: 'MISSING_DISPATCH_AUTH', reason: 'Missing X-Dispatch-Auth token' };
    }

    const secret = getDispatchSigningSecret();
    if (!secret) {
        return { valid: false, code: 'AUTH_SECRET_UNCONFIGURED', reason: 'Gateway signing secret not configured' };
    }

    const parts = token.split('.');
    if (parts.length !== 2 || !parts[0] || !parts[1]) {
        return { valid: false, code: 'MALFORMED_DISPATCH_AUTH', reason: 'Malformed X-Dispatch-Auth token format' };
    }

    const [payloadB64, sigHex] = parts;
    const expectedSigHex = crypto.createHmac('sha256', secret).update(payloadB64).digest('hex');

    const sigBuf = Buffer.from(sigHex, 'utf8');
    const expectedBuf = Buffer.from(expectedSigHex, 'utf8');
    if (sigBuf.length !== expectedBuf.length || !crypto.timingSafeEqual(sigBuf, expectedBuf)) {
        return { valid: false, code: 'INVALID_DISPATCH_SIGNATURE', reason: 'Invalid X-Dispatch-Auth signature' };
    }

    let payload;
    try {
        const jsonStr = Buffer.from(payloadB64, 'base64url').toString('utf8');
        payload = JSON.parse(jsonStr);
    } catch (err) {
        return { valid: false, code: 'INVALID_DISPATCH_PAYLOAD', reason: 'Unparseable X-Dispatch-Auth payload' };
    }

    if (!payload || typeof payload !== 'object') {
        return { valid: false, code: 'INVALID_DISPATCH_PAYLOAD', reason: 'Empty X-Dispatch-Auth payload' };
    }

    if (expectedDispatchId && payload.dispatch_id !== expectedDispatchId) {
        return { valid: false, code: 'DISPATCH_ID_MISMATCH', reason: 'Token dispatch_id does not match request dispatch_id' };
    }

    if (!payload.project_id || !payload.message_id) {
        return { valid: false, code: 'MISSING_BOUND_IDENTITIES', reason: 'Token missing bound project_id or message_id' };
    }

    const fencingToken = Number(payload.fencing_token);
    if (!Number.isInteger(fencingToken) || fencingToken < 1) {
        return { valid: false, code: 'INVALID_FENCING_TOKEN', reason: 'Token missing valid positive integer fencing_token' };
    }

    const leaseExpiresAt = Number(payload.lease_expires_at);
    if (!Number.isFinite(leaseExpiresAt) || nowMs >= leaseExpiresAt) {
        return { valid: false, code: 'DISPATCH_AUTH_EXPIRED', reason: 'Dispatch authorization lease has expired' };
    }

    return {
        valid: true,
        payload: {
            project_id: payload.project_id,
            message_id: payload.message_id,
            dispatch_id: payload.dispatch_id,
            fencing_token: fencingToken,
            lease_expires_at: leaseExpiresAt
        }
    };
}

module.exports = {
    verifyDispatchAuthToken,
    getDispatchSigningSecret
};
