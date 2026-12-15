// Durable Deduplication Store for WhatsApp Gateway Dispatches
// Enforces fail-closed fsync persistence, atomic replacement, corruption protection, and bounded retention

const fs = require('fs');
const path = require('path');
const pino = require('pino');

const logger = pino({ level: process.env.LOG_LEVEL || 'info' });

const DEFAULT_RETENTION_MS = 7 * 24 * 60 * 60 * 1000; // 7 days
const DEFAULT_MAX_ENTRIES = 10000;

class DeduplicationError extends Error {
    constructor(message, code = 'DEDUP_PERSISTENCE_ERROR') {
        super(message);
        this.name = 'DeduplicationError';
        this.code = code;
    }
}

class DeduplicationStore {
    constructor(options = {}) {
        this.dataDir = options.dataDir || process.env.GATEWAY_DATA_DIR || path.join(__dirname, '..', 'data');
        this.journalFile = options.journalFile || path.join(this.dataDir, 'dedup_journal.json');
        this.retentionMs = options.retentionMs !== undefined ? options.retentionMs : DEFAULT_RETENTION_MS;
        this.maxEntries = options.maxEntries !== undefined ? options.maxEntries : DEFAULT_MAX_ENTRIES;
        this.memoryStore = new Map();
        this.inFlightLocks = new Set();
        this.corrupted = false;
        this.corruptionError = null;
        this.initialized = false;
        this.journalContinuityVerified = false;
        this.init();
    }

    init() {
        try {
            if (!fs.existsSync(this.dataDir)) {
                fs.mkdirSync(this.dataDir, { recursive: true });
            }
            if (fs.existsSync(this.journalFile)) {
                const raw = fs.readFileSync(this.journalFile, 'utf8');
                if (!raw || !raw.trim()) {
                    throw new DeduplicationError('Journal file exists but is empty/truncated', 'JOURNAL_CORRUPTED');
                }
                const entries = JSON.parse(raw);
                if (!entries || typeof entries !== 'object') {
                    throw new DeduplicationError('Journal JSON root must be an object or array', 'JOURNAL_CORRUPTED');
                }

                const meta = (!Array.isArray(entries) && entries._meta && typeof entries._meta === 'object') ? entries._meta : null;
                let recoveredInProgress = 0;
                const pairs = Array.isArray(entries)
                    ? entries.filter((item) => item && item.dispatchId).map((item) => [item.dispatchId, item])
                    : Object.entries(entries).filter(([k]) => k !== '_meta');

                this.journalContinuityVerified = pairs.length > 0 || Boolean(meta && meta.established);

                for (const [k, v] of pairs) {
                    // If Gateway crashed/restarted while IN_PROGRESS, provider outcome is ambiguous -> UNCERTAIN
                    if (v && v.status === 'IN_PROGRESS') {
                        v.status = 'UNCERTAIN';
                        v.error = v.error || 'gateway_restarted_while_in_progress';
                        v.updatedAt = new Date().toISOString();
                        v.leaseExpiresAt = 0;
                        recoveredInProgress += 1;
                    }
                    this.memoryStore.set(k, v);
                }

                if (recoveredInProgress > 0) {
                    this._persistSync();
                }
                logger.info(
                    { count: this.memoryStore.size, recoveredInProgress },
                    'Deduplication journal loaded from disk'
                );
            }
            this.corrupted = false;
            this.corruptionError = null;
            this.initialized = true;
        } catch (err) {
            // FAIL CLOSED: Never silently discard or reset an unreadable/corrupted journal
            this.corrupted = true;
            this.corruptionError = err.message;
            this.initialized = false;
            logger.error({ error: err.message, journalFile: this.journalFile }, 'CRITICAL: Deduplication journal corrupted; failing closed');
        }
    }

    _assertHealthy() {
        if (this.corrupted) {
            throw new DeduplicationError(
                `Deduplication journal is corrupted (${this.corruptionError}); failing closed to prevent duplicate sends`,
                'JOURNAL_CORRUPTED'
            );
        }
    }

    _pruneExpiredTerminalEntries() {
        const now = Date.now();
        // 1. Prune terminal entries older than retentionMs (never delete IN_PROGRESS or UNCERTAIN)
        for (const [key, rec] of this.memoryStore.entries()) {
            if (rec && (rec.status === 'SENT' || rec.status === 'FAILED')) {
                const updatedTs = Date.parse(rec.updatedAt || rec.createdAt || 0);
                if (!Number.isNaN(updatedTs) && (now - updatedTs) > this.retentionMs) {
                    this.memoryStore.delete(key);
                }
            }
        }
        // 2. Enforce bounded maxEntries across terminal entries if still over limit
        if (this.memoryStore.size > this.maxEntries) {
            const terminalKeys = [];
            for (const [key, rec] of this.memoryStore.entries()) {
                if (rec && (rec.status === 'SENT' || rec.status === 'FAILED')) {
                    terminalKeys.push({ key, ts: Date.parse(rec.updatedAt || rec.createdAt || 0) || 0 });
                }
            }
            terminalKeys.sort((a, b) => a.ts - b.ts);
            let toRemove = this.memoryStore.size - this.maxEntries;
            for (let i = 0; i < terminalKeys.length && toRemove > 0; i += 1) {
                this.memoryStore.delete(terminalKeys[i].key);
                toRemove -= 1;
            }
        }
    }

    _persistSync() {
        this._assertHealthy();
        this._pruneExpiredTerminalEntries();

        if (!fs.existsSync(this.dataDir)) {
            fs.mkdirSync(this.dataDir, { recursive: true });
        }

        const data = {
            _meta: { established: true, updatedAt: new Date().toISOString() },
            ...Object.fromEntries(this.memoryStore),
        };
        const serialized = JSON.stringify(data, null, 2);
        const tempFile = `${this.journalFile}.tmp`;

        let fd = null;
        try {
            fd = fs.openSync(tempFile, 'w');
            fs.writeSync(fd, serialized, 0, 'utf8');
            fs.fsyncSync(fd);
            fs.closeSync(fd);
            fd = null;

            fs.renameSync(tempFile, this.journalFile);
            this.journalContinuityVerified = true;

            // Best-effort directory metadata fsync (supported on POSIX, may return EINVAL/EPERM on Windows)
            let dirFd = null;
            try {
                dirFd = fs.openSync(this.dataDir, 'r');
                fs.fsyncSync(dirFd);
            } catch (dirErr) {
                if (!['EINVAL', 'EPERM', 'EISDIR', 'EBADF'].includes(dirErr.code)) {
                    throw dirErr;
                }
            } finally {
                if (dirFd !== null) {
                    try { fs.closeSync(dirFd); } catch (_) { /* ignore */ }
                }
            }
        } catch (err) {
            if (fd !== null) {
                try { fs.closeSync(fd); } catch (_) { /* ignore */ }
            }
            logger.error({ error: err.message, code: err.code }, 'CRITICAL: Failed persisting deduplication journal; failing closed');
            throw new DeduplicationError(`Journal persistence failed: ${err.message}`, err.code || 'DEDUP_WRITE_FAILED');
        }
    }

    async claimDispatch(dispatchId, sessionId, leaseSeconds = 60, fencingToken = null) {
        this._assertHealthy();
        if (!dispatchId) return { claimed: true };

        if (this.inFlightLocks.has(dispatchId)) {
            return {
                claimed: false,
                inProgress: true,
                status: 'IN_PROGRESS'
            };
        }

        this.inFlightLocks.add(dispatchId);
        try {
            const now = Date.now();
            const existing = this.memoryStore.get(dispatchId);
            const prevSnapshot = existing ? { ...existing } : null;
            const incomingFence = (fencingToken !== null && fencingToken !== undefined) ? Number(fencingToken) : null;

            if (!existing) {
                const record = {
                    dispatchId,
                    sessionId,
                    status: 'IN_PROGRESS',
                    providerMessageId: null,
                    responsePayload: null,
                    error: null,
                    highestFencingToken: incomingFence || 0,
                    createdAt: new Date().toISOString(),
                    updatedAt: new Date().toISOString(),
                    leaseExpiresAt: now + (leaseSeconds * 1000)
                };
                this.memoryStore.set(dispatchId, record);
                try {
                    this._persistSync();
                } catch (persistErr) {
                    this.memoryStore.delete(dispatchId);
                    throw persistErr;
                }
                return { claimed: true, record };
            }

            if (existing.status === 'SENT') {
                return {
                    claimed: false,
                    deduplicated: true,
                    status: 'SENT',
                    providerMessageId: existing.providerMessageId,
                    response: existing.responsePayload
                };
            }

            if (
                incomingFence !== null &&
                existing.highestFencingToken &&
                incomingFence < existing.highestFencingToken
            ) {
                return {
                    claimed: false,
                    staleFencingToken: true,
                    status: existing.status,
                    highestFencingToken: existing.highestFencingToken
                };
            }

            if (existing.status === 'IN_PROGRESS') {
                if (now < existing.leaseExpiresAt) {
                    return {
                        claimed: false,
                        inProgress: true,
                        status: 'IN_PROGRESS',
                        leaseExpiresAt: existing.leaseExpiresAt
                    };
                }
                existing.leaseExpiresAt = now + (leaseSeconds * 1000);
                if (incomingFence !== null) {
                    existing.highestFencingToken = Math.max(existing.highestFencingToken || 0, incomingFence);
                }
                existing.updatedAt = new Date().toISOString();
                try {
                    this._persistSync();
                } catch (persistErr) {
                    if (prevSnapshot) this.memoryStore.set(dispatchId, prevSnapshot);
                    throw persistErr;
                }
                return { claimed: true, reclaimed: true, record: existing };
            }

            if (existing.status === 'UNCERTAIN') {
                return {
                    claimed: false,
                    uncertain: true,
                    status: 'UNCERTAIN',
                    record: existing
                };
            }

            // FAILED: allow retry with fresh lease
            existing.status = 'IN_PROGRESS';
            existing.leaseExpiresAt = now + (leaseSeconds * 1000);
            if (incomingFence !== null) {
                existing.highestFencingToken = Math.max(existing.highestFencingToken || 0, incomingFence);
            }
            existing.updatedAt = new Date().toISOString();
            try {
                this._persistSync();
            } catch (persistErr) {
                if (prevSnapshot) this.memoryStore.set(dispatchId, prevSnapshot);
                throw persistErr;
            }
            return { claimed: true, retried: true, record: existing };
        } finally {
            this.inFlightLocks.delete(dispatchId);
        }
    }

    async completeDispatch(dispatchId, providerMessageId, responsePayload = {}) {
        this._assertHealthy();
        if (!dispatchId) return;
        const prev = this.memoryStore.get(dispatchId);
        const prevSnapshot = prev ? { ...prev } : null;
        const updated = {
            ...(prev || { dispatchId, createdAt: new Date().toISOString() }),
            status: 'SENT',
            providerMessageId,
            responsePayload,
            updatedAt: new Date().toISOString(),
            leaseExpiresAt: 0
        };
        this.memoryStore.set(dispatchId, updated);
        try {
            this._persistSync();
        } catch (persistErr) {
            if (prevSnapshot) this.memoryStore.set(dispatchId, prevSnapshot);
            else this.memoryStore.delete(dispatchId);
            throw persistErr;
        }
    }

    async failDispatch(dispatchId, error, isUncertain = false) {
        this._assertHealthy();
        if (!dispatchId) return;
        const prev = this.memoryStore.get(dispatchId);
        const prevSnapshot = prev ? { ...prev } : null;
        const updated = {
            ...(prev || { dispatchId, createdAt: new Date().toISOString() }),
            status: isUncertain ? 'UNCERTAIN' : 'FAILED',
            error: String(error),
            updatedAt: new Date().toISOString(),
            leaseExpiresAt: 0
        };
        this.memoryStore.set(dispatchId, updated);
        try {
            this._persistSync();
        } catch (persistErr) {
            if (prevSnapshot) this.memoryStore.set(dispatchId, prevSnapshot);
            else this.memoryStore.delete(dispatchId);
            throw persistErr;
        }
    }

    getDispatch(dispatchId) {
        this._assertHealthy();
        return this.memoryStore.get(dispatchId) || null;
    }

    resetForTesting() {
        this.memoryStore.clear();
        this.inFlightLocks.clear();
        this.corrupted = false;
        this.corruptionError = null;
        try {
            if (fs.existsSync(this.journalFile)) {
                fs.unlinkSync(this.journalFile);
            }
        } catch (e) {
            // Ignore in tests
        }
    }
}

const defaultStore = new DeduplicationStore();

module.exports = {
    DeduplicationStore,
    DeduplicationError,
    defaultStore
};
