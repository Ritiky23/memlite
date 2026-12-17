import * as vscode from 'vscode';
import * as path from 'path';
import * as fs from 'fs';
import { MemoryDatabase, InvariantItem, MemoryNode, FileActionItem } from './database';
import { extractInSourcePurpose } from './codelens';
import { BridgeSearchResult, PythonBridgeClient } from './pythonBridge';

const MAX_INVARIANT_ITEMS = 6;
const MAX_ACTION_ITEMS = 3;
const MAX_MEMORY_ITEMS = 3;
const MAX_GRAPH_ITEMS = 4;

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

/**
 * Extracts 1-hop local file imports (TS/JS relative imports and Python local imports)
 * so invariants & decisions on directly depended modules surface automatically.
 */
export function extract1HopImports(document: vscode.TextDocument): string[] {
    const dir = path.dirname(document.fileName);
    const maxLines = Math.min(document.lineCount, 120);
    const imports = new Set<string>();

    const tsImportRegex = /(?:import\s+[^'"]*?\s+from\s+|import\s+|require\s*\(\s*)['"](\.[^'"]+)['"]/g;
    const pyFromRegex = /^\s*from\s+(\.[a-zA-Z0-9_.]+|[a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)+)\s+import\b/;

    const tryResolve = (baseTarget: string): string | null => {
        const exts = ['', '.ts', '.tsx', '.js', '.jsx', '.py', '/index.ts', '/index.js', '/__init__.py'];
        for (const ext of exts) {
            const candidate = baseTarget + ext;
            if (fs.existsSync(candidate) && fs.statSync(candidate).isFile()) {
                return toRelativeUnixPath(candidate);
            }
        }
        return null;
    };

    for (let i = 0; i < maxLines; i++) {
        const line = document.lineAt(i).text;
        let match: RegExpExecArray | null;
        tsImportRegex.lastIndex = 0;
        while ((match = tsImportRegex.exec(line)) !== null) {
            const resolved = tryResolve(path.resolve(dir, match[1]));
            if (resolved) imports.add(resolved);
        }

        const pyMatch = pyFromRegex.exec(line);
        if (pyMatch && pyMatch[1]) {
            const mod = pyMatch[1];
            const workspaceRoot = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath;
            const targetBase = mod.startsWith('.')
                ? path.resolve(dir, mod.replace(/^\.+/, '').replace(/\./g, '/'))
                : workspaceRoot
                    ? path.resolve(workspaceRoot, mod.replace(/\./g, '/'))
                    : null;
            if (targetBase) {
                const resolved = tryResolve(targetBase);
                if (resolved) imports.add(resolved);
            }
        }
    }

    return Array.from(imports).slice(0, 8);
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
    importedFiles?: string[];
    invariants: InvariantItem[];
    actions: FileActionItem[];
    memories: MemoryNode[];
    graphHits?: BridgeSearchResult[];
}): string {
    const headerTarget = params.symbolName ? `${params.relFile} -> ${params.symbolName}` : params.relFile;
    const lines: string[] = [`[MEMLITE SCOPED CONTEXT: ${headerTarget}]`];

    if (params.purpose) {
        lines.push(`Purpose: ${truncateText(params.purpose, 180)}`);
    }

    if (params.importedFiles && params.importedFiles.length > 0) {
        lines.push(`1-Hop Dependencies: ${params.importedFiles.map((f) => path.basename(f)).join(', ')}`);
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

    if (params.graphHits && params.graphHits.length > 0) {
        lines.push(`Semantic & Graph Matches (memlite.db):`);
        for (const hit of params.graphHits.slice(0, MAX_GRAPH_ITEMS)) {
            lines.push(`- [${hit.category}] ${truncateText(hit.content, 170)}`);
        }
    }

    if (lines.length === 1) {
        lines.push(`No recorded invariants or prior decisions for this scope yet.`);
    }

    return lines.join('\n');
}

/**
 * Builds a compact, token-budgeted context capsule for the active file, cursor symbol,
 * and 1-hop imported dependencies (combining local invariants + unified SQLite/FAISS/Graph hits).
 */
export async function copyScopedContextCommand(
    db: MemoryDatabase,
    stageToChat: (text: string, prefix?: string) => Promise<void>,
    pythonBridge?: PythonBridgeClient,
    currentProject?: string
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
    const importedFiles = extract1HopImports(document);

    // Combine active file/symbol invariants, 1-hop dependency invariants, and global invariants
    const scopedInvs = db.getInvariantsForFileOrSymbol(relFile, symbolName ? [symbolName] : [], false);
    const depInvs = importedFiles.flatMap((imp) => db.getInvariantsForFileOrSymbol(imp, [], false));
    const globalInvs = db.getActiveInvariants('global').filter((inv) => inv.scope === 'global');

    const seenIds = new Set<string>();
    const invariants: InvariantItem[] = [];
    for (const inv of [...scopedInvs, ...depInvs, ...globalInvs]) {
        if (!seenIds.has(inv.id)) {
            seenIds.add(inv.id);
            invariants.push(inv);
        }
    }

    const actions = collectRecentFileActions(db, relFile, symbolName);
    const memories = symbolName ? db.getMemoriesForSymbol(symbolName).slice(-MAX_MEMORY_ITEMS).reverse() : [];

    // Query unified Python SQLite/FAISS/CognitiveGraph engine when available
    const searchQuery = [symbolName, purpose, path.basename(relFile)].filter(Boolean).join(' ');
    const graphHits = pythonBridge
        ? await pythonBridge.searchContext(searchQuery, [relFile, ...importedFiles], currentProject, MAX_GRAPH_ITEMS)
        : [];

    const capsule = formatScopedCapsule({
        relFile,
        symbolName,
        purpose,
        importedFiles,
        invariants,
        actions,
        memories,
        graphHits,
    });

    const approxTokens = Math.ceil(capsule.length / 4);
    await stageToChat(capsule, `🧠 MemLite (~${approxTokens} tokens)`);
}
