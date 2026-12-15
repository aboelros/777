/**
 * Webhook dispatcher for WhatsApp Baileys Gateway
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

function getCallbackSecret(explicitSecret) {
    if (explicitSecret && typeof explicitSecret === 'string') {
        const trimmed = explicitSecret.trim();
        if (trimmed.length >= 16 && !FORBIDDEN_SECRETS.has(trimmed.toLowerCase())) {
            return trimmed;
        }
    }
    const envSecret = process.env.CALLBACK_SECRET || process.env.INTERNAL_SECRET;
    if (envSecret && typeof envSecret === 'string') {
        const trimmed = envSecret.trim();
        if (trimmed.length >= 16 && !FORBIDDEN_SECRETS.has(trimmed.toLowerCase())) {
            return trimmed;
        }
    }
    return null;
}

async function sendWebhook(backendUrl, endpoint, payload, secret, logger) {
    if (!backendUrl) return;

    const hmacKey = getCallbackSecret(secret);
    if (!hmacKey) {
        if (logger) {
            logger.warn({ endpoint }, 'Webhook dispatch aborted: no valid callback secret configured');
        }
        return;
    }

    try {
        const timestamp = Math.floor(Date.now() / 1000).toString();
        const payloadStr = JSON.stringify(payload);
        const signature = crypto.createHmac('sha256', hmacKey).update(timestamp + '.' + payloadStr).digest('hex');

        const fetch = (await import('node-fetch')).default;
        const targetUrl = `${backendUrl.replace(/\/+$/, '')}/${endpoint.replace(/^\/+/, '')}`;

        const res = await fetch(targetUrl, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-WA-Signature': signature,
                'X-WA-Timestamp': timestamp
            },
            body: payloadStr
        });

        if (logger) {
            logger.info({ status: res.status, endpoint }, 'Webhook dispatched to backend');
        }
    } catch (error) {
        if (logger) {
            logger.warn({ error: error.message, endpoint }, 'Failed to dispatch webhook');
        }
    }
}

function resolveBackendUrl() {
    const raw = process.env.BACKEND_URL;
    if (!raw || typeof raw !== 'string') {
        return null;
    }
    const trimmed = raw.trim();
    if (!trimmed || trimmed.includes('onrender.com')) {
        return null;
    }
    return trimmed;
}

module.exports = {
    sendWebhook,
    resolveBackendUrl,
    getCallbackSecret
};
