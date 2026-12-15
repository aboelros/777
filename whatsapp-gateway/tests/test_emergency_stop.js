const assert = require('assert');
const net = require('net');
const crypto = require('crypto');

const { sendSessionMessage } = require('../src/handlers/messageHandler');
const { EmergencyStopError, EMERGENCY_STOP_KEY } = require('../src/security/emergencyStop');
const { verifyDispatchAuthToken } = require('../src/dispatchAuth');

function startMockRedisServer(getValueFn, expectedPassword = 'test-redis-password') {
    return new Promise((resolve) => {
        const server = net.createServer((socket) => {
            let buf = '';
            socket.on('data', (chunk) => {
                buf += chunk.toString('utf8');
                while (buf.includes('\r\n')) {
                    const lines = buf.split('\r\n');
                    if (!lines[0].startsWith('*')) break;
                    const argc = parseInt(lines[0].slice(1), 10);
                    const neededLines = 1 + argc * 2;
                    if (lines.length < neededLines + 1) break;
                    const cmd = [];
                    for (let i = 0; i < argc; i++) {
                        cmd.push(lines[2 + i * 2]);
                    }
                    buf = lines.slice(neededLines).join('\r\n');
                    const op = (cmd[0] || '').toUpperCase();
                    if (op === 'AUTH') {
                        const pw = cmd[cmd.length - 1];
                        if (pw === expectedPassword) socket.write('+OK\r\n');
                        else socket.write('-ERR invalid password\r\n');
                    } else if (op === 'GET') {
                        const val = getValueFn(cmd[1]);
                        if (val === null || val === undefined) {
                            socket.write('$-1\r\n');
                        } else {
                            const s = String(val);
                            socket.write(`$${Buffer.byteLength(s, 'utf8')}\r\n${s}\r\n`);
                        }
                    } else {
                        socket.write('-ERR unsupported\r\n');
                    }
                }
            });
        });
        server.listen(0, '127.0.0.1', () => {
            const addr = server.address();
            resolve({ server, url: `redis://:${encodeURIComponent(expectedPassword)}@127.0.0.1:${addr.port}/0` });
        });
    });
}

function makeSignedDispatchToken(secret, dispatchId) {
    const payload = {
        dispatch_id: dispatchId,
        project_id: 'proj-1',
        message_id: 'msg-1',
        fencing_token: 42,
        lease_expires_at: Date.now() + 120000
    };
    const encoded = Buffer.from(JSON.stringify(payload), 'utf8').toString('base64url');
    const sig = crypto.createHmac('sha256', secret).update(encoded).digest('hex');
    return `${encoded}.${sig}`;
}

async function runEmergencyStopTests() {
    console.log('\n--- RUNNING TEST SUITE: GATEWAY EMERGENCY STOP FAIL-CLOSED ---');
    const origRedisUrl = process.env.REDIS_URL;
    const origGlobalStop = process.env.GLOBAL_EMERGENCY_STOP;
    const origSecret = process.env.WHATSAPP_GATEWAY_CALLBACK_SECRET;
    delete process.env.GLOBAL_EMERGENCY_STOP;

    let currentStopValue = '1';
    const mock = await startMockRedisServer((key) => (key === EMERGENCY_STOP_KEY ? currentStopValue : null));

    let sendCalls = 0;
    const fakeSocket = {
        sendMessage: async () => {
            sendCalls += 1;
            return { key: { id: 'wa-msg-1' } };
        }
    };

    try {
        // 1. Emergency Stop = 1 -> no send
        process.env.REDIS_URL = mock.url;
        currentStopValue = '1';
        await assert.rejects(
            () => sendSessionMessage(fakeSocket, '201000000000', 'hello'),
            (err) => err instanceof EmergencyStopError && err.reason === 'active_in_redis'
        );
        assert.strictEqual(sendCalls, 0, 'Socket sendMessage must not be called when emergency stop is 1');
        console.log('   ✓ Emergency Stop = 1 blocks outbound send');

        // 2. Missing key -> no send
        currentStopValue = null;
        await assert.rejects(
            () => sendSessionMessage(fakeSocket, '201000000000', 'hello'),
            (err) => err instanceof EmergencyStopError && err.reason === 'missing_key'
        );
        assert.strictEqual(sendCalls, 0);
        console.log('   ✓ Missing Redis key fails closed');

        // 3. Missing REDIS_URL -> no send
        delete process.env.REDIS_URL;
        await assert.rejects(
            () => sendSessionMessage(fakeSocket, '201000000000', 'hello'),
            (err) => err instanceof EmergencyStopError && err.reason === 'missing_redis_url'
        );
        assert.strictEqual(sendCalls, 0);
        console.log('   ✓ Missing REDIS_URL fails closed');

        // 4. Redis unavailable -> no send
        process.env.REDIS_URL = 'redis://:test-redis-password@127.0.0.1:1/0';
        await assert.rejects(
            () => sendSessionMessage(fakeSocket, '201000000000', 'hello'),
            (err) => err instanceof EmergencyStopError
        );
        assert.strictEqual(sendCalls, 0);
        console.log('   ✓ Unreachable Redis fails closed');

        // 5. Emergency Stop = 0 + valid vs invalid dispatch HMAC
        process.env.REDIS_URL = mock.url;
        currentStopValue = '0';
        process.env.WHATSAPP_GATEWAY_CALLBACK_SECRET = 'unit-test-dispatch-secret-key';
        const badAuth = verifyDispatchAuthToken('invalid.token', 'dispatch-1');
        assert.strictEqual(badAuth.valid, false, 'Invalid HMAC must be rejected even when emergency stop is 0');

        const validToken = makeSignedDispatchToken(process.env.WHATSAPP_GATEWAY_CALLBACK_SECRET, 'dispatch-1');
        const goodAuth = verifyDispatchAuthToken(validToken, 'dispatch-1');
        assert.strictEqual(goodAuth.valid, true, 'Valid HMAC must be accepted');

        const res = await sendSessionMessage(fakeSocket, '201000000000', 'hello');
        assert.strictEqual(sendCalls, 1);
        assert.strictEqual(res.status, 'sent');
        console.log('   ✓ Emergency Stop = 0 permits send only with valid authorization');
    } finally {
        mock.server.close();
        if (origRedisUrl !== undefined) process.env.REDIS_URL = origRedisUrl; else delete process.env.REDIS_URL;
        if (origGlobalStop !== undefined) process.env.GLOBAL_EMERGENCY_STOP = origGlobalStop; else delete process.env.GLOBAL_EMERGENCY_STOP;
        if (origSecret !== undefined) process.env.WHATSAPP_GATEWAY_CALLBACK_SECRET = origSecret; else delete process.env.WHATSAPP_GATEWAY_CALLBACK_SECRET;
    }
}

runEmergencyStopTests().catch((err) => {
    console.error(err);
    process.exit(1);
});
