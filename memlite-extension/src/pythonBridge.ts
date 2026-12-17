import * as path from 'path';
import { ChildProcessWithoutNullStreams, spawn } from 'child_process';
import { resolvePythonCommand } from './mcpConnector';

export interface BridgeSearchResult {
    id: string;
    content: string;
    category: string;
    score: number;
    files?: string[];
    symbols?: string[];
}

export interface IngestStepPayload {
    stepKey: string;
    question: string;
    answer: string;
    project: string;
    contextType: string;
    filesTouched: string[];
    symbols: string[];
    conversationId: string;
}

interface PendingRequest {
    resolve: (value: any) => void;
    reject: (reason?: any) => void;
    timer: NodeJS.Timeout;
}

/**
 * Persistent stdio JSON-RPC client for `python -m memlite.bridge`.
 * Degrades gracefully when Python or the `memlite` package is unavailable.
 */
export class PythonBridgeClient {
    private proc: ChildProcessWithoutNullStreams | null = null;
    private buffer = '';
    private nextId = 1;
    private pending = new Map<number, PendingRequest>();
    private unavailable = false;
    private pythonCmd: string | null = null;

    private ensureStarted(): boolean {
        if (this.unavailable) return false;
        if (this.proc && !this.proc.killed) return true;

        if (!this.pythonCmd) {
            const resolved = resolvePythonCommand();
            if (!resolved.verified) {
                this.unavailable = true;
                return false;
            }
            this.pythonCmd = resolved.command;
        }

        try {
            const cwd = path.dirname(this.pythonCmd);
            this.proc = spawn(this.pythonCmd, ['-m', 'memlite.bridge'], {
                stdio: ['pipe', 'pipe', 'pipe'],
                cwd: cwd && cwd !== '.' ? undefined : undefined,
            });
        } catch (err) {
            console.warn('MemLite Bridge: failed to spawn Python bridge:', err);
            this.unavailable = true;
            return false;
        }

        this.proc.stdout.on('data', (chunk: Buffer) => {
            this.buffer += chunk.toString('utf8');
            let newlineIdx = this.buffer.indexOf('\n');
            while (newlineIdx !== -1) {
                const line = this.buffer.slice(0, newlineIdx).trim();
                this.buffer = this.buffer.slice(newlineIdx + 1);
                if (line) this.handleLine(line);
                newlineIdx = this.buffer.indexOf('\n');
            }
        });

        this.proc.stderr.on('data', (chunk: Buffer) => {
            const msg = chunk.toString('utf8').trim();
            if (msg) console.log(`MemLite Bridge: ${msg}`);
        });

        this.proc.on('exit', () => {
            this.rejectAllPending(new Error('MemLite Python bridge exited'));
            this.proc = null;
        });

        this.proc.on('error', () => {
            this.unavailable = true;
            this.rejectAllPending(new Error('MemLite Python bridge error'));
            this.proc = null;
        });

        return true;
    }

    private handleLine(line: string): void {
        try {
            const msg = JSON.parse(line);
            const id = msg.id;
            if (typeof id !== 'number') return;
            const req = this.pending.get(id);
            if (!req) return;
            clearTimeout(req.timer);
            this.pending.delete(id);
            if (msg.error) {
                req.reject(new Error(String(msg.error)));
            } else {
                req.resolve(msg.result);
            }
        } catch {
            // Ignore malformed non-JSON lines
        }
    }

    private rejectAllPending(err: Error): void {
        for (const [, req] of this.pending) {
            clearTimeout(req.timer);
            req.reject(err);
        }
        this.pending.clear();
    }

    private call<T>(method: string, params: Record<string, any>, timeoutMs: number): Promise<T | null> {
        if (!this.ensureStarted() || !this.proc) {
            return Promise.resolve(null);
        }

        const id = this.nextId++;
        return new Promise<T | null>((resolve) => {
            const timer = setTimeout(() => {
                this.pending.delete(id);
                resolve(null);
            }, timeoutMs);

            this.pending.set(id, {
                resolve: (val) => resolve(val as T),
                reject: () => resolve(null),
                timer,
            });

            try {
                this.proc!.stdin.write(JSON.stringify({ id, method, params }) + '\n', 'utf8');
            } catch {
                clearTimeout(timer);
                this.pending.delete(id);
                resolve(null);
            }
        });
    }

    public async ingestStep(payload: IngestStepPayload): Promise<void> {
        await this.call('ingest_step', payload, 8000);
    }

    public async curateFact(payload: {
        fact: string;
        category: 'Architecture' | 'BugFix' | 'CodeDecision' | 'Workaround';
        files: string[];
        symbols: string[];
        project: string;
        stepKey?: string;
    }): Promise<boolean> {
        const res = await this.call<{ status?: string }>('curate_fact', payload, 8000);
        return res?.status === 'curated';
    }

    public async purgeNoise(): Promise<number> {
        const res = await this.call<{ archived?: number }>('purge_noise', {}, 8000);
        return res?.archived ?? 0;
    }

    public async searchContext(
        query: string,
        filePaths: string[],
        project?: string,
        k: number = 4
    ): Promise<BridgeSearchResult[]> {
        const res = await this.call<{ results?: BridgeSearchResult[] }>(
            'search_context',
            { query, filePaths, project, k },
            2500
        );
        return res?.results ?? [];
    }

    public async migrateJson(jsonPath: string, limit: number = 150): Promise<{ migrated?: number } | null> {
        return await this.call<{ migrated?: number }>('migrate_json', { jsonPath, limit }, 15000);
    }

    public async consolidate(): Promise<void> {
        await this.call('consolidate', {}, 10000);
    }

    public stop(): void {
        this.rejectAllPending(new Error('Bridge stopped'));
        if (this.proc && !this.proc.killed) {
            try {
                this.proc.kill();
            } catch {
                // Ignore kill errors on shutdown
            }
        }
        this.proc = null;
    }
}
