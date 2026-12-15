// Fail-closed Global Emergency Stop enforcement against authoritative Redis key.

const net = require('net');
const tls = require('tls');

const EMERGENCY_STOP_KEY = 'automio:global:emergency_stop';

class EmergencyStopError extends Error {
    constructor(reason) {
        super(`Outbound dispatch halted by global emergency stop (${reason})`);
        this.name = 'EmergencyStopError';
        this.code = 'global_emergency_stop_active';
        this.statusCode = 503;
        this.reason = reason;
    }
}

function encodeRespCommand(args) {
    let out = `*${args.length}\r\n`;
    for (const arg of args) {
        const buf = Buffer.from(String(arg), 'utf8');
        out += `$${buf.length}\r\n${buf.toString('utf8')}\r\n`;
    }
    return out;
}

function parseRespReply(buf, offset = 0) {
    if (offset >= buf.length) return null;
    const prefix = String.fromCharCode(buf[offset]);
    const crlf = buf.indexOf('\r\n', offset);
    if (crlf === -1) return null;
    const header = buf.slice(offset + 1, crlf).toString('utf8');

    if (prefix === '+') return { type: 'ok', value: header, nextOffset: crlf + 2 };
    if (prefix === '-') return { type: 'err', value: header, nextOffset: crlf + 2 };
    if (prefix === '$') {
        const len = parseInt(header, 10);
        if (Number.isNaN(len)) return { type: 'err', value: 'invalid_bulk_len', nextOffset: crlf + 2 };
        if (len === -1) return { type: 'bulk', value: null, nextOffset: crlf + 2 };
        const end = crlf + 2 + len;
        if (buf.length < end + 2) return null;
        return { type: 'bulk', value: buf.slice(crlf + 2, end).toString('utf8'), nextOffset: end + 2 };
    }
    return { type: 'err', value: `unsupported_resp_${prefix}`, nextOffset: crlf + 2 };
}

function queryRedisKey(redisUrl, key, timeoutMs = 1000) {
    return new Promise((resolve, reject) => {
        let parsed;
        try {
            parsed = new URL(redisUrl);
        } catch {
            return reject(new Error('invalid_redis_url'));
        }
        if (parsed.protocol !== 'redis:' && parsed.protocol !== 'rediss:') {
            return reject(new Error('unsupported_redis_protocol'));
        }

        const port = parsed.port ? parseInt(parsed.port, 10) : 6379;
        const host = parsed.hostname || '127.0.0.1';
        const password = parsed.password ? decodeURIComponent(parsed.password) : '';
        const username = parsed.username ? decodeURIComponent(parsed.username) : '';

        const commands = [];
        if (password) {
            commands.push(username ? ['AUTH', username, password] : ['AUTH', password]);
        }
        commands.push(['GET', key]);

        const expectedReplies = commands.length;
        const replies = [];
        let buffer = Buffer.alloc(0);
        let settled = false;

        const finish = (err, val) => {
            if (settled) return;
            settled = true;
            try { sock.destroy(); } catch (_) {}
            if (err) reject(err);
            else resolve(val);
        };

        const connectOpts = { host, port };
        const sock = parsed.protocol === 'rediss:'
            ? tls.connect({ ...connectOpts, rejectUnauthorized: true })
            : net.createConnection(connectOpts);

        sock.setTimeout(timeoutMs);
        sock.on('timeout', () => finish(new Error('redis_timeout')));
        sock.on('error', (err) => finish(new Error(`redis_error:${err.message}`)));
        sock.on('connect', () => {
            sock.write(commands.map(encodeRespCommand).join(''));
        });
        sock.on('data', (chunk) => {
            buffer = Buffer.concat([buffer, chunk]);
            let offset = 0;
            while (replies.length < expectedReplies) {
                const parsedReply = parseRespReply(buffer, offset);
                if (!parsedReply) break;
                offset = parsedReply.nextOffset;
                replies.push(parsedReply);
                if (parsedReply.type === 'err') {
                    return finish(new Error(`redis_reply_err:${parsedReply.value}`));
                }
            }
            buffer = buffer.slice(offset);
            if (replies.length === expectedReplies) {
                finish(null, replies[replies.length - 1].value);
            }
        });
    });
}

async function checkEmergencyStop(options = {}) {
    const envOverride = String(process.env.GLOBAL_EMERGENCY_STOP || '').trim().toLowerCase();
    if (envOverride === '1' || envOverride === 'true' || envOverride === 'yes') {
        return { active: true, reason: 'env_override' };
    }

    const redisUrl = options.redisUrl !== undefined ? options.redisUrl : process.env.REDIS_URL;
    if (!redisUrl || !String(redisUrl).trim()) {
        return { active: true, reason: 'missing_redis_url' };
    }

    try {
        const val = await queryRedisKey(String(redisUrl).trim(), EMERGENCY_STOP_KEY, options.timeoutMs || 1000);
        const norm = val === null || val === undefined ? '' : String(val).trim().toLowerCase();
        if (norm === '0') {
            return { active: false, reason: 'explicit_zero' };
        }
        if (norm === '1') {
            return { active: true, reason: 'active_in_redis' };
        }
        return { active: true, reason: norm ? 'malformed_value' : 'missing_key' };
    } catch (err) {
        return { active: true, reason: err.message || 'redis_unavailable' };
    }
}

async function assertEmergencyStopInactive(options = {}) {
    const status = await checkEmergencyStop(options);
    if (status.active) {
        throw new EmergencyStopError(status.reason);
    }
    return status;
}

module.exports = {
    EMERGENCY_STOP_KEY,
    EmergencyStopError,
    checkEmergencyStop,
    assertEmergencyStopInactive
};
