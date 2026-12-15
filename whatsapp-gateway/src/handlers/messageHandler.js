// WhatsApp Message Handler - Normalization, sending, and dispatching

const { sendWebhook, resolveBackendUrl } = require('../webhook');
const { assertEmergencyStopInactive } = require('../security/emergencyStop');

function normalizeJid(to) {
    const cleanTo = String(to || '').trim();
    if (cleanTo.includes('@')) {
        return cleanTo;
    }
    const digits = cleanTo.replace(/\D/g, '');
    if (digits.length >= 15) {
        return `${digits}@lid`;
    }
    return `${digits}@s.whatsapp.net`;
}

const MEDIA_TYPES = new Set(['image', 'video', 'audio', 'document']);

function buildMediaPayload(mediaUrl, mediaType, caption, extra = {}) {
    if (!mediaUrl || typeof mediaUrl !== 'string') {
        throw new Error(`Missing media_url for ${mediaType} message`);
    }
    const trimmed = mediaUrl.trim();
    let mediaSource;
    let detectedMime = extra.mimetype;

    if (/^https?:\/\//i.test(trimmed)) {
        mediaSource = { url: trimmed };
    } else if (trimmed.startsWith('data:')) {
        const commaIdx = trimmed.indexOf(',');
        if (commaIdx === -1) throw new Error('Malformed data URI');
        const header = trimmed.slice(5, commaIdx);
        const mime = header.split(';')[0].trim();
        if (mime && !detectedMime) detectedMime = mime;
        mediaSource = Buffer.from(trimmed.slice(commaIdx + 1), 'base64');
    } else {
        mediaSource = Buffer.from(trimmed, 'base64');
    }

    const payload = { [mediaType]: mediaSource };
    if (caption) payload.caption = caption;
    if (detectedMime) payload.mimetype = detectedMime;
    if (mediaType === 'document' && extra.file_name) payload.fileName = extra.file_name;
    return payload;
}

async function sendSessionMessage(socket, to, message, messageType = 'text', extra = {}) {
    if (!socket) {
        throw new Error('Socket not initialized');
    }
    const jid = normalizeJid(to);
    const options = extra && extra.quoting ? { quoted: extra.quoting } : undefined;
    let content;

    if (messageType === 'text') {
        content = { text: message };
    } else if (MEDIA_TYPES.has(messageType)) {
        const mediaUrl = (extra && extra.media_url) || '';
        const caption = (extra && extra.caption) !== undefined ? extra.caption : message;
        content = buildMediaPayload(mediaUrl, messageType, caption, extra);
    } else {
        throw new Error(`Unsupported message type: ${messageType}`);
    }

    if (extra && Array.isArray(extra.mentions) && extra.mentions.length > 0) {
        content.mentions = extra.mentions;
    }

    await assertEmergencyStopInactive();
    const result = await socket.sendMessage(jid, content, options);
    return {
        message_id: result.key.id,
        status: 'sent',
        timestamp: new Date()
    };
}

async function handleIncomingMessage(sessionId, metadata, msg, logger) {
    await sendWebhook(
        resolveBackendUrl(),
        '/api/v1/webhooks/wa_gateway',
        { session_id: sessionId, message: msg, metadata: metadata || {} },
        process.env.CALLBACK_SECRET,
        logger
    );
}

module.exports = {
    normalizeJid,
    sendSessionMessage,
    handleIncomingMessage
};
