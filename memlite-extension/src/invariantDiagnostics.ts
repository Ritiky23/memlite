import * as vscode from 'vscode';
import * as path from 'path';
import { MemoryDatabase, InvariantItem } from './database';

interface CompiledRule {
    invariant: InvariantItem;
    regex: RegExp;
    explicitPattern: boolean;
}

const STOP_TERMS = new Set([
    'this', 'that', 'these', 'those', 'them', 'then', 'here', 'there',
    'code', 'file', 'files', 'data', 'text', 'line', 'lines', 'function',
    'method', 'class', 'any', 'all', 'the', 'and', 'for', 'with', 'from',
    'never', 'avoid', 'don', 'dont', 'not', 'use', 'using', 'raw', 'old',
]);

// Common package/framework aliases so e.g. "Never use Pytorch" also catches `import torch`.
const KNOWN_ALIASES: Record<string, string[]> = {
    pytorch: ['pytorch', 'torch'],
    tensorflow: ['tensorflow', 'tf'],
    javascript: ['javascript'],
    typescript: ['typescript'],
    lodash: ['lodash'],
    axios: ['axios'],
    moment: ['moment'],
    jquery: ['jquery', '\\$\\('],
    console: ['console\\.log'],
    print: ['\\bprint\\('],
};

function escapeRegex(str: string): string {
    return str.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function globToRegex(glob: string): RegExp {
    const normalized = glob.replace(/\\/g, '/');
    let out = '^';
    for (let i = 0; i < normalized.length; i++) {
        const ch = normalized[i];
        if (ch === '*') {
            if (normalized[i + 1] === '*') {
                if (normalized[i + 2] === '/') {
                    out += '(?:.*/)?';
                    i += 2;
                } else {
                    out += '.*';
                    i += 1;
                }
            } else {
                out += '[^/]*';
            }
        } else if (ch === '?') {
            out += '[^/]';
        } else if ('.+^${}()|[]\\'.includes(ch)) {
            out += '\\' + ch;
        } else {
            out += ch;
        }
    }
    return new RegExp(out + '$', 'i');
}

function matchesAnyGlob(relPath: string, globs: string[]): boolean {
    const cleanFile = relPath.replace(/\\/g, '/');
    const fileBase = path.basename(cleanFile);
    return globs.some((g) => {
        const re = globToRegex(g);
        return re.test(cleanFile) || re.test(fileBase);
    });
}

function ruleMatchesFile(inv: InvariantItem, relPath: string): boolean {
    if (inv.exclude && inv.exclude.length > 0 && matchesAnyGlob(relPath, inv.exclude)) {
        return false;
    }
    if (inv.files && inv.files.length > 0) {
        return matchesAnyGlob(relPath, inv.files);
    }
    return scopeMatchesFile(inv.scope, relPath);
}

function scopeMatchesFile(scope: string, filePath: string): boolean {
    const cleanScope = (scope || 'global').replace(/^file:/i, '').replace(/\\/g, '/').toLowerCase().trim();
    if (!cleanScope || cleanScope === 'global') return true;

    const cleanFile = filePath.replace(/\\/g, '/').toLowerCase();
    const fileBase = path.basename(cleanFile);
    const scopeBase = path.basename(cleanScope);
    return (
        cleanFile.includes(cleanScope) ||
        cleanScope.includes(cleanFile) ||
        fileBase === cleanScope ||
        fileBase === scopeBase
    );
}

function hasInlineIgnore(lineText: string): boolean {
    return /memlite-ignore\b/i.test(lineText);
}

function isCommentLine(trimmed: string): boolean {
    return (
        trimmed.startsWith('//') ||
        trimmed.startsWith('#') ||
        trimmed.startsWith('/*') ||
        trimmed.startsWith('*') ||
        trimmed.startsWith('"""') ||
        trimmed.startsWith("'''")
    );
}

function inferForbiddenTerm(content: string): string | null {
    const match = /\b(?:never\s+use|do\s+not\s+use|don'?t\s+use|avoid\s+using|avoid|forbidden\s*:|banned\s*:|ban)\s+`?([a-zA-Z0-9_.\-/]+)`?/i.exec(content);
    if (!match || !match[1]) return null;
    const term = match[1].replace(/[.,;:!?)'"]+$/g, '').trim().toLowerCase();
    if (term.length < 3 || STOP_TERMS.has(term)) return null;
    return term;
}

export function compileInvariantRule(inv: InvariantItem): CompiledRule | null {
    if (inv.status !== 'ACTIVE' || inv.ruleType !== 'NEGATIVE_CONSTRAINT') {
        return null;
    }

    if (inv.pattern && inv.pattern.trim().length > 0) {
        try {
            return {
                invariant: inv,
                regex: new RegExp(inv.pattern.trim(), 'gi'),
                explicitPattern: true,
            };
        } catch {
            return {
                invariant: inv,
                regex: new RegExp(escapeRegex(inv.pattern.trim()), 'gi'),
                explicitPattern: true,
            };
        }
    }

    const term = inferForbiddenTerm(inv.content);
    if (!term) return null;

    const aliases = KNOWN_ALIASES[term];
    const source = aliases
        ? `\\b(?:${aliases.join('|')})\\b`
        : `\\b${escapeRegex(term)}\\b`;

    return {
        invariant: inv,
        regex: new RegExp(source, 'gi'),
        explicitPattern: false,
    };
}

/**
 * Live Invariant Squiggles ("ESLint for AI Code").
 * Flags active NEGATIVE_CONSTRAINT violations in the editor and Problems panel
 * so both developers and AI agents (Cursor, Antigravity, Claude Code) catch them immediately.
 */
export class MemLiteInvariantDiagnostics implements vscode.Disposable {
    private collection: vscode.DiagnosticCollection;
    private db: MemoryDatabase;
    private disposables: vscode.Disposable[] = [];
    private editTimer: NodeJS.Timeout | null = null;
    private compiledRules: CompiledRule[] = [];

    constructor(db: MemoryDatabase) {
        this.db = db;
        this.collection = vscode.languages.createDiagnosticCollection('memlite');
        this.rebuildRules();

        this.db.onInvariantsChanged(() => {
            this.rebuildRules();
            this.scanVisibleEditors();
        });

        this.disposables.push(
            vscode.workspace.onDidOpenTextDocument((doc) => this.scanDocument(doc)),
            vscode.workspace.onDidSaveTextDocument((doc) => this.scanDocument(doc)),
            vscode.workspace.onDidCloseTextDocument((doc) => this.collection.delete(doc.uri)),
            vscode.workspace.onDidChangeTextDocument((evt) => {
                if (this.editTimer) clearTimeout(this.editTimer);
                this.editTimer = setTimeout(() => {
                    this.scanDocument(evt.document);
                }, 300);
            }),
            vscode.window.onDidChangeActiveTextEditor((editor) => {
                if (editor) this.scanDocument(editor.document);
            })
        );

        this.scanVisibleEditors();
    }

    private rebuildRules(): void {
        const active = this.db.getActiveInvariants();
        const compiled: CompiledRule[] = [];
        for (const inv of active) {
            const rule = compileInvariantRule(inv);
            if (rule) compiled.push(rule);
        }
        this.compiledRules = compiled;
    }

    public scanVisibleEditors(): void {
        this.collection.clear();
        for (const editor of vscode.window.visibleTextEditors) {
            this.scanDocument(editor.document);
        }
    }

    public scanDocument(document: vscode.TextDocument): void {
        if (document.uri.scheme !== 'file') return;

        // Skip huge files and non-code metadata files to keep editor latency near zero
        if (document.lineCount > 5000) return;
        const base = path.basename(document.fileName).toLowerCase();
        if (base === 'memlite_db.json' || base === 'invariants.json' || base === 'rules.json' || base === 'changelog.md') {
            this.collection.delete(document.uri);
            return;
        }

        const relPath = vscode.workspace.asRelativePath(document.uri, false);
        const applicable = this.compiledRules.filter((r) =>
            ruleMatchesFile(r.invariant, relPath)
        );
        if (applicable.length === 0) {
            this.collection.delete(document.uri);
            return;
        }

        const diagnostics: vscode.Diagnostic[] = [];
        for (let lineIdx = 0; lineIdx < document.lineCount; lineIdx++) {
            const lineText = document.lineAt(lineIdx).text;
            const trimmed = lineText.trim();
            if (!trimmed) continue;

            // Respect inline `memlite-ignore` on this line or the immediately preceding line
            if (hasInlineIgnore(lineText)) continue;
            if (lineIdx > 0 && hasInlineIgnore(document.lineAt(lineIdx - 1).text)) continue;

            const isComment = isCommentLine(trimmed);
            for (const rule of applicable) {
                if (isComment && !rule.explicitPattern) continue;

                rule.regex.lastIndex = 0;
                let match: RegExpExecArray | null;
                while ((match = rule.regex.exec(lineText)) !== null) {
                    const startCol = match.index;
                    const endCol = startCol + Math.max(match[0].length, 1);
                    const range = new vscode.Range(lineIdx, startCol, lineIdx, endCol);

                    const severity = rule.invariant.severity === 'error'
                        ? vscode.DiagnosticSeverity.Error
                        : vscode.DiagnosticSeverity.Warning;
                    const diag = new vscode.Diagnostic(
                        range,
                        `MemLite Invariant Violated [${rule.invariant.ruleType}]: "${rule.invariant.content}"`,
                        severity
                    );
                    diag.source = 'MemLite';
                    diag.code = rule.invariant.id;
                    diagnostics.push(diag);

                    if (diagnostics.length >= 50) break;
                }
                if (diagnostics.length >= 50) break;
            }
            if (diagnostics.length >= 50) break;
        }

        this.collection.set(document.uri, diagnostics);
    }

    public dispose(): void {
        if (this.editTimer) clearTimeout(this.editTimer);
        this.collection.dispose();
        for (const d of this.disposables) {
            d.dispose();
        }
    }
}

/**
 * Provides a lightbulb Quick Fix on MemLite diagnostic squiggles to copy the constraint
 * directly into clipboard/AI chat so the agent fixes the violation cleanly.
 */
export class MemLiteInvariantCodeActionProvider implements vscode.CodeActionProvider {
    public provideCodeActions(
        _document: vscode.TextDocument,
        _range: vscode.Range | vscode.Selection,
        context: vscode.CodeActionContext
    ): vscode.CodeAction[] {
        const actions: vscode.CodeAction[] = [];
        for (const diag of context.diagnostics) {
            if (diag.source !== 'MemLite') continue;
            const fix = new vscode.CodeAction(
                'Copy MemLite Invariant for AI Agent',
                vscode.CodeActionKind.QuickFix
            );
            fix.diagnostics = [diag];
            fix.command = {
                command: 'memlite.copyDiagnosticInvariant',
                title: 'Copy MemLite Invariant for AI Agent',
                arguments: [diag.message],
            };
            actions.push(fix);

            const ignoreFix = new vscode.CodeAction(
                'Ignore this line (memlite-ignore)',
                vscode.CodeActionKind.QuickFix
            );
            ignoreFix.diagnostics = [diag];
            ignoreFix.command = {
                command: 'memlite.ignoreDiagnosticLine',
                title: 'Ignore this line (memlite-ignore)',
                arguments: [_document.uri, diag.range.start.line],
            };
            actions.push(ignoreFix);
        }
        return actions;
    }
}
