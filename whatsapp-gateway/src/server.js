// Express Server - WhatsApp Baileys Gateway

require('dotenv').config();
const express = require('express');
const cors = require('cors');
const pino = require('pino');
const { v4: uuidv4 } = require('uuid');
const SessionManager = require('./SessionManager');
const { sendSessionMessage } = require('./handlers/messageHandler');
const authMiddleware = require('./middleware/auth');
const { runMigrations } = require('./db/migrate');
const { defaultStore: dedupStore } = require('./deduplication');
const { verifyDispatchAuthToken } = require('./dispatchAuth');
const { assertEmergencyStopInactive, EmergencyStopError } = require('./security/emergencyStop');

const app = express();
const logger = pino({ level: process.env.LOG_LEVEL || 'info' });
const sessionManager = new SessionManager(process.env.SESSION_DIR || './sessions');

app.use(cors());
app.use(express.json());

// Health check
app.get('/health', (req, res) => {
    res.json({
        status: 'ok',
        timestamp: new Date(),
        sessions: sessionManager.getAllSessions().length
    });
});

// Readiness check (verifies PostgreSQL connectivity and deduplication journal)
app.get('/health/ready', async (req, res) => {
    try {
        const { getPool } = require('./db/pool');
        const pool = getPool();
        await pool.query('SELECT 1');
        res.json({
            status: 'ready',
            database: 'connected',
            journal_continuity_verified: Boolean(dedupStore.journalContinuityVerified),
            timestamp: new Date()
        });
    } catch (error) {
        res.status(503).json({
            status: 'not_ready',
            database: 'disconnected',
            error: error.message,
            timestamp: new Date()
        });
    }
});

// Root endpoint
app.get('/', (req, res) => {
    res.json({
        name: 'WhatsApp Baileys Gateway',
        version: '1.0.0',
        status: 'running',
        endpoints: {
            health: '/health',
            sessions: '/sessions',
            documentation: 'See README.md for API documentation'
        }
    });
});

// Create a new session
app.post('/sessions', authMiddleware, async (req, res) => {
    const startTime = Date.now();
    try {
        const { project_id, integration_id, metadata } = req.body;
        logger.info({ project_id, integration_id }, 'Received session creation request');

        const sessionId = integration_id || uuidv4();
        const sessionData = await sessionManager.createSession(sessionId, {
            project_id,
            integration_id,
            ...metadata
        });

        const duration = Date.now() - startTime;
        logger.info({ sessionId, duration }, 'Session created via API');
        res.json({ status: 'success', ...sessionData });
    } catch (error) {
        logger.error({ error: error.message, stack: error.stack }, 'Failed to create session');
        res.status(500).json({ status: 'error', message: error.message });
    }
});

// Get session status
app.get('/sessions/:sessionId', authMiddleware, (req, res) => {
    try {
        const { sessionId } = req.params;
        const status = sessionManager.getSessionStatus(sessionId);
        res.json({ status: 'success', ...status });
    } catch (error) {
        logger.error({ error: error.message }, 'Failed to get session status');
        res.status(500).json({ status: 'error', message: error.message });
    }
});

// Get all sessions
app.get('/sessions', authMiddleware, (req, res) => {
    try {
        const sessions = sessionManager.getAllSessions();
        res.json({ status: 'success', sessions, count: sessions.length });
    } catch (error) {
        logger.error({ error: error.message }, 'Failed to get sessions');
        res.status(500).json({ status: 'error', message: error.message });
    }
});

// Close a session
app.post('/sessions/:sessionId/close', authMiddleware, async (req, res) => {
    try {
        const { sessionId } = req.params;
        const result = await sessionManager.closeSession(sessionId);
        logger.info({ sessionId }, 'Session closed via API');
        res.json({ status: 'success', ...result });
    } catch (error) {
        logger.error({ error: error.message }, 'Failed to close session');
        res.status(500).json({ status: 'error', message: error.message });
    }
});

// Send a message with durable idempotency deduplication
app.post('/sessions/:sessionId/messages', authMiddleware, async (req, res) => {
    const { sessionId } = req.params;
    const { to, message = '', message_type = 'text', extra = {}, dispatch_id } = req.body;
    const mediaUrl = extra && typeof extra === 'object' ? extra.media_url : undefined;
    const dispatchId = req.headers['x-dispatch-id'] || dispatch_id || (extra && extra.dispatch_id);

    try {
        await assertEmergencyStopInactive();

        if (!to || (message_type === 'text' && !message) || (message_type !== 'text' && !mediaUrl)) {
            return res.status(400).json({
                status: 'error',
                message: message_type === 'text'
                    ? 'Missing required fields: to, message'
                    : 'Missing required fields: to, extra.media_url'
            });
        }

        // Check cryptographic dispatch authorization & deduplication claim if dispatchId is provided
        if (dispatchId) {
            const dispatchAuthHeader = req.headers['x-dispatch-auth'];
            let fencingToken = req.headers['x-fencing-token'] ? Number(req.headers['x-fencing-token']) : null;
            const requireDispatchAuth = process.env.REQUIRE_DISPATCH_AUTH !== undefined
                ? process.env.REQUIRE_DISPATCH_AUTH === 'true'
                : process.env.NODE_ENV === 'production';
            if (dispatchAuthHeader || requireDispatchAuth) {
                const authCheck = verifyDispatchAuthToken(dispatchAuthHeader, dispatchId);
                if (!authCheck.valid) {
                    logger.warn({ sessionId, dispatchId, code: authCheck.code }, 'Dispatch authorization rejected');
                    return res.status(403).json({
                        status: 'error',
                        code: authCheck.code,
                        message: authCheck.reason,
                        dispatch_id: dispatchId
                    });
                }
                fencingToken = authCheck.payload.fencing_token;
            }

            const claim = await dedupStore.claimDispatch(dispatchId, sessionId, 60, fencingToken);
            if (!claim.claimed) {
                if (claim.deduplicated) {
                    logger.info({ sessionId, dispatchId, providerMessageId: claim.providerMessageId }, 'Deduplicated duplicate message dispatch request');
                    return res.json({
                        status: 'success',
                        id: claim.providerMessageId,
                        deduplicated: true,
                        ...(claim.response || {})
                    });
                }
                if (claim.staleFencingToken) {
                    logger.warn({ sessionId, dispatchId, highest: claim.highestFencingToken }, 'Stale fencing token rejected');
                    return res.status(409).json({
                        status: 'stale_fencing_token',
                        message: 'Stale fencing token rejected by gateway',
                        highest_fencing_token: claim.highestFencingToken,
                        dispatch_id: dispatchId
                    });
                }
                if (claim.inProgress) {
                    logger.warn({ sessionId, dispatchId }, 'Concurrent message dispatch rejected with active lease');
                    return res.status(409).json({
                        status: 'in_progress',
                        message: 'Dispatch already in progress with active lease',
                        dispatch_id: dispatchId
                    });
                }
                if (claim.uncertain) {
                    return res.status(502).json({
                        status: 'uncertain',
                        message: 'Previous dispatch outcome is uncertain; reconciliation required',
                        dispatch_id: dispatchId
                    });
                }
            }
        }

        const session = sessionManager.sessions.get(sessionId);
        if (!session) throw new Error('Session not found');
        if (session.status !== 'connected') throw new Error(`Session is ${session.status}, not connected`);

        const result = await sendSessionMessage(session.socket, to, message, message_type, extra || {});
        session.lastActivity = new Date();

        if (dispatchId) {
            const providerMsgId = result.id || result.message_id || (result.key && result.key.id) || 'unknown';
            await dedupStore.completeDispatch(dispatchId, providerMsgId, result);
        }

        logger.info({ sessionId, to, message_type, dispatchId }, 'Message sent via API');
        res.json({ status: 'success', ...result });
    } catch (error) {
        if (error instanceof EmergencyStopError || error.code === 'global_emergency_stop_active') {
            logger.warn({ sessionId, dispatchId, reason: error.reason }, 'Outbound WhatsApp dispatch halted by global emergency stop');
            return res.status(503).json({
                status: 'halted',
                code: 'global_emergency_stop_active',
                message: error.message,
                dispatch_id: dispatchId
            });
        }
        logger.error({ error: error.message, dispatchId }, 'Failed to send message');
        if (dispatchId && error.name !== 'DeduplicationError') {
            const isUncertain = error.name === 'TimeoutError' ||
                (typeof error.message === 'string' && (
                    error.message.includes('timeout') ||
                    error.message.includes('socket hang up') ||
                    error.message.includes('ECONNRESET')
                ));
            try {
                await dedupStore.failDispatch(dispatchId, error.message, isUncertain);
            } catch (persistErr) {
                logger.error({ error: persistErr.message, dispatchId }, 'Fail-closed: unable to record dispatch failure');
                return res.status(500).json({ status: 'error', message: persistErr.message });
            }
            if (isUncertain) {
                return res.status(504).json({ status: 'uncertain', message: error.message, dispatch_id: dispatchId });
            }
        }
        res.status(500).json({ status: 'error', message: error.message });
    }
});

// Query dispatch state for reconciliation
app.get('/sessions/:sessionId/dispatches/:dispatchId', authMiddleware, async (req, res) => {
    try {
        const { dispatchId } = req.params;
        const record = dedupStore.getDispatch(dispatchId);
        if (!record) {
            return res.status(404).json({
                status: 'not_found',
                authoritative: Boolean(dedupStore.journalContinuityVerified),
                retention_ms: dedupStore.retentionMs,
                dispatch_id: dispatchId
            });
        }
        res.json({ status: 'success', dispatch: record });
    } catch (error) {
        logger.error({ error: error.message }, 'Failed to query dispatch status');
        res.status(500).json({ status: 'error', message: error.message });
    }
});

// Error handling middleware
app.use((err, req, res, next) => {
    logger.error({ error: err.message, stack: err.stack }, 'Unhandled error');
    res.status(500).json({ status: 'error', message: 'Internal server error' });
});

// Start Server with Database Migrations and Auto-Restoration
const PORT = process.env.PORT || 3000;

async function start() {
    try {
        await runMigrations();
        logger.info('Database schema verified on gateway boot');
    } catch (err) {
        logger.error({ error: err.message, code: err.code, details: err.details }, 'Fatal: database schema verification failed on boot');
        process.exit(1);
    }

    const server = app.listen(PORT, '0.0.0.0', async () => {
        logger.info({ port: PORT }, 'WhatsApp Baileys Gateway started');
        console.log(`\n🚀 WhatsApp Baileys Gateway running on port ${PORT}`);
        await sessionManager.restoreActiveSessions();
    });

    const shutdown = async (signal) => {
        logger.info({ signal }, 'Shutting down gracefully...');
        server.close(async () => {
            await sessionManager.shutdown();
            process.exit(0);
        });
        setTimeout(() => {
            logger.warn('Forced shutdown timeout triggered');
            process.exit(1);
        }, 10000);
    };

    process.on('SIGINT', () => shutdown('SIGINT'));
    process.on('SIGTERM', () => shutdown('SIGTERM'));
}

start();
