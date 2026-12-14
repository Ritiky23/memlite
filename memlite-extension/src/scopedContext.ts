import * as vscode from 'vscode';
import * as path from 'path';
import { MemoryDatabase, InvariantItem, MemoryNode, FileActionItem } from './database';
import { extractInSourcePurpose } from './codelens';

const MAX_INVARIANT_ITEMS = 6;
const MAX_ACTION_ITEMS = 3;
const MAX_MEMORY_ITEMS = 3;

function toRelativeUnixPath(fsPath: string): string {
    const root = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath;
    if (root) {
        const rel = path.relative(root, fsPath);
        if (!rel.startsWith('..') && !path.isAbsolute(rel)) {
            return rel.replace(/\\/g, '/');
        }
    }
    return fsPath.replace(/\\/g, '/');
}

function truncateText(text: string, maxChars: number): string {
    const clean = text.replace(/\s+/g, ' ').trim();
    if (clean.length <= maxChars) return clean;
    return clean.slice(0, maxChars - 3).trimEnd() + '...';
}

function findInnermostSymbol(
    symbols: vscode.DocumentSymbol[],
    pos: vscode.Position
): vscode.DocumentSymbol | null {
    const preferredKinds = new Set([
        vscode.SymbolKind.Function,
        vscode.SymbolKind.Method,
        vscode.SymbolKind.Constructor,
        vscode.SymbolKind.Class,
        vscode.SymbolKind.Interface,
        vscode.SymbolKind.Variable,
    ]);

    for (const sym of symbols) {
        if (!sym.range.contains(pos)) continue;
        if (sym.children && sym.children.length > 0) {
            const nested = findInnermostSymbol(sym.children, pos);
            if (nested) return nested;
        }
        if (preferredKinds.has(sym.kind)) {
            return sym;
        }
    }
    return null;
}

function fallbackSymbolAtCursor(document: vscode.TextDocument, cursorLine: number): { name: string; line: number } | null {
    const declRegex = /(?:export\s+(?:default\s+)?)?(?:public|private|protected|static|async\s+)*\s*(?:def|class|function|const|let|var)\s+([a-zA-Z0-9_]+)/;
    for (let i = cursorLine; i >= Math.max(0, cursorLine - 40); i--) {
        const lineText = document.lineAt(i).text;
        const match = declRegex.exec(lineText);
        if (match && match[1]) {
            return { name: match[1], line: i };
        }
    }
    return null;
}

async function resolveSymbolAtCursor(
    document: vscode.TextDocument,
    position: vscode.Position
): Promise<{ name: string; line: number } | null> {
    try {
        const docSymbols = await vscode.commands.executeCommand<vscode.DocumentSymbol[]>(
            'vscode.executeDocumentSymbolProvider',
            document.uri
        );
        if (Array.isArray(docSymbols) && docSymbols.length > 0) {
            const match = findInnermostSymbol(docSymbols, position);
            if (match) {
                return { name: match.name, line: match.selectionRange.start.line };
            }
        }
    } catch {
        // Fallback below if language server hasn't indexed yet
    }
    return fallbackSymbolAtCursor(document, position.line);
}

function collectRecentFileActions(
    db: MemoryDatabase,
    relFile: string,
    symbolName: string | null
): FileActionItem[] {
    if (symbolName) {
        const symActions = db.getFileActionsForSymbol(symbolName);
        if (symActions.length > 0) return symActions.slice(-MAX_ACTION_ITEMS).reverse();
    }
    const cleanTarget = relFile.toLowerCase();
    const baseTarget = path.basename(cleanTarget);
    const allActions = db.getGraphData().fileActions || [];
    return allActions
        .filter((a) => {
            const p = (a.filePath || '').replace(/\\/g, '/').toLowerCase();
            return p === cleanTarget || p.endsWith('/' + baseTarget) || path.basename(p) === baseTarget;
        })
        .slice(-MAX_ACTION_ITEMS)
        .reverse();
}

export function formatScopedCapsule(params: {
    relFile: string;
    symbolName: string | null;
    purpose: string | null;
    invariants: InvariantItem[];
    actions: FileActionItem[];
    memories: MemoryNode[];
}): string {
    const headerTarget = params.symbolName ? `${params.relFile} -> ${params.symbolName}` : params.relFile;
    const lines: string[] = [`[MEMLITE SCOPED CONTEXT: ${headerTarget}]`];

    if (params.purpose) {
        lines.push(`Purpose: ${truncateText(params.purpose, 180)}`);
    }

    if (params.invariants.length > 0) {
        lines.push(`Active Invariants (Do Not Violate):`);
        for (const inv of params.invariants.slice(0, MAX_INVARIANT_ITEMS)) {
            lines.push(`- [${inv.ruleType}] ${truncateText(inv.content, 160)}`);
        }
    }

    if (params.actions.length > 0) {
        lines.push(`Recent Changes:`);
        for (const act of params.actions) {
            const summary = act.intent ? truncateText(act.intent, 120) : `${act.action} (+${act.linesAdded}/-${act.linesRemoved})`;
            lines.push(`- [${act.action.toUpperCase()}] ${summary}`);
        }
    }

    if (params.memories.length > 0) {
        lines.push(`Key Past Decisions:`);
        for (const mem of params.memories.slice(0, MAX_MEMORY_ITEMS)) {
            lines.push(`- ${truncateText(mem.question, 90)} -> ${truncateText(mem.answer, 140)}`);
        }
    }

    if (lines.length === 1) {
        lines.push(`No recorded invariants or prior decisions for this scope yet.`);
    }

    return lines.join('\n');
}

/**
 * Builds a compact, token-budgeted context capsule for the active file & cursor symbol
 * and stages it into AI chat + clipboard.
 */
export async function copyScopedContextCommand(
    db: MemoryDatabase,
    stageToChat: (text: string, prefix?: string) => Promise<void>
): Promise<void> {
    const editor = vscode.window.activeTextEditor;
    if (!editor || editor.document.uri.scheme !== 'file') {
        vscode.window.showInformationMessage('MemLite: Open a source file first to copy scoped context.');
        return;
    }

    const { document, selection } = editor;
    const relFile = toRelativeUnixPath(document.fileName);
    const symbolInfo = await resolveSymbolAtCursor(document, selection.active);
    const symbolName = symbolInfo?.name ?? null;
    const purpose = symbolInfo ? extractInSourcePurpose(document, symbolInfo.line) : null;

    // Combine file/symbol invariants with top global invariants, deduplicated by id
    const scopedInvs = db.getInvariantsForFileOrSymbol(relFile, symbolName ? [symbolName] : [], false);
    const globalInvs = db.getActiveInvariants('global').filter((inv) => inv.scope === 'global');
    const seenIds = new Set<string>();
    const invariants: InvariantItem[] = [];
    for (const inv of [...scopedInvs, ...globalInvs]) {
        if (!seenIds.has(inv.id)) {
            seenIds.add(inv.id);
            invariants.push(inv);
        }
    }

    const actions = collectRecentFileActions(db, relFile, symbolName);
    const memories = symbolName ? db.getMemoriesForSymbol(symbolName).slice(-MAX_MEMORY_ITEMS).reverse() : [];

    const capsule = formatScopedCapsule({
        relFile,
        symbolName,
        purpose,
        invariants,
        actions,
        memories,
    });

    const approxTokens = Math.ceil(capsule.length / 4);
    await stageToChat(capsule, `🧠 MemLite (~${approxTokens} tokens)`);
}
