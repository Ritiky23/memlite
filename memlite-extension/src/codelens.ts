import * as vscode from 'vscode';
import * as path from 'path';
import { MemoryDatabase, MemoryNode, FileActionItem, InvariantItem } from './database';

export function extractInSourcePurpose(document: vscode.TextDocument, lineIdx: number): string | null {
    if (lineIdx < 0 || lineIdx >= document.lineCount) return null;
    const isPython = document.fileName.endsWith('.py');

    // Python-specific docstring support (first expression inside def/class)
    if (isPython && lineIdx < document.lineCount - 1) {
        const nextLine = document.lineAt(lineIdx + 1).text.trim();
        if (nextLine.startsWith('"""') || nextLine.startsWith("'''")) {
            const quote = nextLine.startsWith('"""') ? '"""' : "'''";
            if (nextLine.endsWith(quote) && nextLine.length > 6) {
                return nextLine.slice(3, -3).trim();
            }
            const docLines: string[] = [nextLine.slice(3).trim()];
            for (let i = lineIdx + 2; i < Math.min(document.lineCount, lineIdx + 15); i++) {
                const l = document.lineAt(i).text.trim();
                if (l.endsWith(quote)) {
                    docLines.push(l.slice(0, -3).trim());
                    break;
                }
                docLines.push(l);
            }
            const combined = docLines.filter(Boolean).join(' ');
            return combined.length > 180 ? combined.substring(0, 177) + '...' : combined;
        }
    }

    // Standard leading comment inspection (JS, TS, JSX, TSX, Java, Go, Rust, C, etc.)
    // Inspect ONLY immediately preceding contiguous lines (at most 1 empty line before declaration)
    const commentLines: string[] = [];
    let inBlockComment = false;
    let allowedBlankLines = 1;

    for (let i = lineIdx - 1; i >= Math.max(0, lineIdx - 15); i--) {
        const rawLine = document.lineAt(i).text.trim();

        if (!rawLine) {
            if (commentLines.length > 0) {
                // Empty line above an already identified comment block: stop reading further up
                break;
            }
            if (--allowedBlankLines < 0) {
                // More than 1 blank line before any comment: stop
                break;
            }
            continue;
        }

        if (rawLine.endsWith('*/')) {
            inBlockComment = true;
            const content = rawLine.replace(/\*\/$/, '').replace(/^\/\*+\s*/, '').trim();
            if (content && !isJSDocTag(content) && !isTrivialComment(content)) {
                commentLines.unshift(content);
            }
            if (rawLine.startsWith('/*')) {
                inBlockComment = false;
                break;
            }
        } else if (inBlockComment) {
            const content = rawLine.replace(/^\*+\s*/, '').replace(/^\/\*+\s*/, '').trim();
            if (content && !isJSDocTag(content) && !isTrivialComment(content)) {
                commentLines.unshift(content);
            }
            if (rawLine.startsWith('/*')) {
                inBlockComment = false;
                break;
            }
        } else if (rawLine.startsWith('//') || rawLine.startsWith('#')) {
            const content = rawLine.replace(/^(?:\/\/|#)\s*/, '').trim();
            if (!isTrivialComment(content) && !isJSDocTag(content)) {
                commentLines.unshift(content);
            }
        } else {
            // Encountered non-comment code line before declaration (e.g. `};` or `const x = 1;`): stop immediately!
            break;
        }
    }

    if (commentLines.length > 0) {
        const combined = commentLines.join(' ').trim();
        if (combined.length >= 8) {
            return combined.length > 180 ? combined.substring(0, 177) + '...' : combined;
        }
    }

    return null;
}

function isJSDocTag(line: string): boolean {
    return /^@(param|returns?|typedef|property|type|template|throws|see|example|author|version|since|deprecated|extends|implements)\b/i.test(line);
}

function isTrivialComment(comment: string): boolean {
    const lower = comment.toLowerCase();
    if (lower.startsWith('eslint-') || lower.startsWith('@ts-') || lower.startsWith('prettier-') || 
        lower.startsWith('todo') || lower.startsWith('fixme') || lower.startsWith('pragma') ||
        lower.startsWith('istanbul') || lower.startsWith('c8') || lower.startsWith('noinspection')) {
        return true;
    }
    // Exclude commented-out code
    if (/^(?:const|let|var|import|export|return|if|for|while|switch|function)\b/.test(lower) && /;|\{|\}/.test(lower)) {
        return true;
    }
    // Exclude divider lines
    if (/^[-=*#_/]{3,}$/.test(comment)) {
        return true;
    }
    return comment.length < 5;
}

export class MemLiteCodeLensProvider implements vscode.CodeLensProvider {
    private db: MemoryDatabase;
    private onDidChangeCodeLensesEmitter: vscode.EventEmitter<void> = new vscode.EventEmitter<void>();
    public readonly onDidChangeCodeLenses: vscode.Event<void> = this.onDidChangeCodeLensesEmitter.event;

    constructor(db: MemoryDatabase) {
        this.db = db;
        this.db.onInvariantsChanged(() => {
            this.refresh();
        });
    }

    public refresh(): void {
        this.onDidChangeCodeLensesEmitter.fire();
    }

    public provideCodeLenses(
        document: vscode.TextDocument,
        token: vscode.CancellationToken
    ): vscode.CodeLens[] {
        const lenses: vscode.CodeLens[] = [];
        const text = document.getText();
        const lines = text.split('\n');

        const symbolRegex = /(?:(?:export\s+(?:default\s+)?)?(?:public|private|protected|static|async\s+)*\s*(?:def|class|function|(?:const|let|var))\s+|(?:\b(?:public|private|protected|static|async)\s+)+)([a-zA-Z0-9_]+)/g;

        const relFile = this.getCleanRelPath(document.fileName);

        // File-level safeguards banner on line 0 if file-level rules exist
        const fileInvariants = this.db.getInvariantsForFileOrSymbol(relFile, [], false);
        if (fileInvariants.length > 0) {
            const firstLineRange = new vscode.Range(0, 0, 0, Math.min(lines[0]?.length || 0, 80));
            lenses.push(new vscode.CodeLens(firstLineRange, {
                title: `🛡️ MemLite: File Safeguards (${fileInvariants.length} rule${fileInvariants.length > 1 ? 's' : ''} in ${path.basename(relFile)})`,
                command: 'memlite.explainSymbol',
                arguments: [path.basename(relFile), relFile, [], [], fileInvariants]
            }));
        }

        for (let lineIdx = 0; lineIdx < lines.length; lineIdx++) {
            if (token.isCancellationRequested) break;
            const line = lines[lineIdx];
            let match;
            while ((match = symbolRegex.exec(line)) !== null) {
                const symbol = match[1];
                if (!symbol || symbol.length <= 2) continue;

                const memories = this.db.getMemoriesForSymbol(symbol);
                const fileActions = this.db.getFileActionsForSymbol(symbol);
                // Exact symbol match only: do NOT attach other functions' rules here
                const invariants = this.db.getInvariantsForFileOrSymbol(relFile, [symbol], true);

                // CodeLens should ONLY appear if MemLite has tracked history or active safeguards
                const hasMemLiteData = invariants.length > 0 || fileActions.length > 0 || memories.length > 0;
                if (!hasMemLiteData) continue;

                const inSourcePurpose = extractInSourcePurpose(document, lineIdx);
                const range = new vscode.Range(lineIdx, match.index, lineIdx, match.index + match[0].length);

                let title = `🧠 MemLite: Why this exists`;
                if (invariants.length > 0) {
                    title = `🔒 MemLite: Invariant Protected (${invariants.length} rule${invariants.length > 1 ? 's' : ''})`;
                } else if (inSourcePurpose) {
                    const shortPurpose = inSourcePurpose.length > 55 ? inSourcePurpose.substring(0, 52) + '...' : inSourcePurpose;
                    title = `🧠 MemLite: ${shortPurpose}`;
                } else if (fileActions.length > 0) {
                    const latestAction = fileActions[fileActions.length - 1];
                    const cleanTitle = this.extractCleanActionTitle(latestAction, symbol);
                    title = cleanTitle ? `🧠 MemLite: ${cleanTitle}` : `🧠 MemLite: Origin tracked (${fileActions.length} change${fileActions.length > 1 ? 's' : ''})`;
                } else if (memories.length > 0) {
                    const sessionTitle = this.db.getSessionTitle(memories[0].conversationId);
                    if (sessionTitle && sessionTitle.trim().length > 3) {
                        const shortSession = sessionTitle.length > 40 ? sessionTitle.substring(0, 37) + '...' : sessionTitle;
                        title = `🧠 MemLite: Session: ${shortSession}`;
                    } else {
                        const count = memories.length;
                        title = `🧠 MemLite: Why this exists (${count} past decision${count > 1 ? 's' : ''})`;
                    }
                }

                const lens = new vscode.CodeLens(range, {
                    title,
                    command: 'memlite.explainSymbol',
                    arguments: [symbol, relFile, memories, fileActions, invariants]
                });

                lenses.push(lens);
            }
        }

        return lenses;
    }

    private extractCleanActionTitle(fa: FileActionItem, symbol: string): string | null {
        const intent = (fa.intent || '').trim();
        const isConversationalStory = /^(?:in\s+\w+|when\s+i|i\s+(?:asked|noticed|saw|tried|opened|think|dont|do not|have|want)|why\s+|how\s+|can\s+you|could\s+you|what\s+|where\s+|is\s+there)\b/i.test(intent);
        const isFiller = /^(?:continue|contnue|yes|no|ok|proceed|next|go ahead|do it|fix it|run|please|thanks?)\b/i.test(intent) || intent.length < 10;

        if (!isFiller && !isConversationalStory && intent.length >= 10 && intent.length <= 60 && !intent.includes('\n')) {
            return intent;
        }

        const actionVerb = fa.action === 'created' ? 'Created' : 'Updated';
        let diffCount = '';
        if (fa.diffSummary) {
            const m = fa.diffSummary.match(/([+-]\d+\s+lines?(?:,\s*[+-]\d+\s+lines?)?)/i);
            if (m) diffCount = ` (${m[1]})`;
        } else if (fa.linesAdded || fa.linesRemoved) {
            diffCount = ` (+${fa.linesAdded || 0}, -${fa.linesRemoved || 0})`;
        }
        return `${actionVerb} \`${symbol}\`${diffCount}`;
    }

    private getCleanRelPath(filePath: string): string {
        const norm = filePath.replace(/\\/g, '/');
        const wsFolder = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath.replace(/\\/g, '/');
        if (wsFolder && norm.startsWith(wsFolder)) {
            return norm.substring(wsFolder.length).replace(/^\/+/, '');
        }
        return path.basename(norm);
    }
}

export class MemLiteHoverProvider implements vscode.HoverProvider {
    private db: MemoryDatabase;

    constructor(db: MemoryDatabase) {
        this.db = db;
    }

    public provideHover(
        document: vscode.TextDocument,
        position: vscode.Position,
        token: vscode.CancellationToken
    ): vscode.Hover | null {
        const range = document.getWordRangeAtPosition(position);
        if (!range) return null;

        const word = document.getText(range);
        if (!word || word.length <= 2) return null;

        const relFile = this.getCleanRelPath(document.fileName);
        const memories = this.db.getMemoriesForSymbol(word);
        const fileActions = this.db.getFileActionsForSymbol(word);
        const rawInvariants = this.db.getInvariantsForFileOrSymbol(relFile, [word], true);

        // Avoid repeating invariants that are already shown by a live MemLite diagnostic on this range
        const diagIds = new Set(
            vscode.languages.getDiagnostics(document.uri)
                .filter(d => d.source === 'MemLite' && d.range.intersection(range))
                .map(d => String(d.code || ''))
                .filter(Boolean)
        );
        const invariants = rawInvariants.filter(inv => !diagIds.has(inv.id));

        const inSourcePurpose = diagIds.size > 0 ? null : extractInSourcePurpose(document, position.line);

        // Only show Hover popup if MemLite has non-duplicate context for this symbol
        const hasMemLiteData = invariants.length > 0 || fileActions.length > 0 || memories.length > 0 || Boolean(inSourcePurpose);
        if (!hasMemLiteData) {
            return null;
        }

        const md = new vscode.MarkdownString();
        md.isTrusted = true;
        md.supportHtml = true;

        md.appendMarkdown(`### 🧠 MemLite: \`${word}\`\n\n`);

        // Tier 1: In-source declared purpose (Ground Truth, only if genuinely present above declaration)
        if (inSourcePurpose) {
            md.appendMarkdown(`#### 📌 Declared Purpose (Source):\n> ${inSourcePurpose}\n\n`);
        }

        // Tier 2: Invariants & Safeguards
        if (invariants.length > 0) {
            md.appendMarkdown(`#### 🔒 Active Safeguards & Invariants:\n`);
            invariants.forEach(inv => {
                md.appendMarkdown(`- **[${inv.ruleType}]** "${inv.content}"\n`);
            });
            md.appendMarkdown(`\n`);
        }

        // Tier 3: Code Evolution (Diff changes without conversational prompt leaks)
        if (fileActions.length > 0) {
            md.appendMarkdown(`#### 🛠️ Code Evolution:\n`);
            fileActions.slice(-2).forEach(fa => {
                md.appendMarkdown(`${this.extractActionDetails(fa, word)}\n`);
            });
            md.appendMarkdown(`\n`);
        }

        // Tier 4: Past Decisions & Sessions (Filtered from CLI commands, code blocks, and chatbot chatter)
        if (memories.length > 0) {
            const cleanMems = this.extractCleanMemories(memories, word);
            if (cleanMems.length > 0) {
                md.appendMarkdown(`#### 💡 Past Decisions & Sessions:\n`);
                cleanMems.slice(0, 2).forEach(cm => {
                    md.appendMarkdown(`• **${cm.title}** *(${cm.date})*\n`);
                    if (cm.snippet) {
                        md.appendMarkdown(`  > ${cm.snippet}\n`);
                    }
                });
                md.appendMarkdown(`\n`);
            }
        }

        md.appendMarkdown(`---\n*[Click CodeLens above symbol for full decision timeline & diffs]*\n`);

        return new vscode.Hover(md, range);
    }

    private extractCleanMemories(memories: MemoryNode[], symbol: string): { title: string; date: string; snippet?: string }[] {
        const results: { title: string; date: string; snippet?: string }[] = [];

        for (const m of memories) {
            const date = m.timestamp ? new Date(m.timestamp).toLocaleDateString() : 'Past Session';

            // Curated memories already carry a crisp LLM-authored title (question) and description (answer)
            if (m.tags && m.tags.includes('curated') && m.question && m.answer) {
                results.unshift({
                    title: m.question.trim(),
                    date,
                    snippet: m.answer.trim(),
                });
                continue;
            }

            // 1. Session Title / Topic
            let title = '';
            const sessionTitle = this.db.getSessionTitle(m.conversationId);
            if (sessionTitle && sessionTitle.trim().length > 3) {
                title = `Session: ${sessionTitle.trim()}`;
            } else if (m.project && m.project !== 'General' && m.project !== 'Default Project') {
                title = `Session in ${m.project}`;
            } else {
                title = `Evolution of \`${symbol}\``;
            }

            // 2. Technical snippet strictly devoid of CLI command spam, code blocks, or chatbot filler
            const snippet = this.extractCleanSnippet(m.answer, symbol);
            results.push({ title, date, snippet: snippet || undefined });
        }

        return results;
    }

    private extractCleanSnippet(answer: string, symbol: string): string | null {
        if (!answer) return null;

        // Split answer and filter out all CLI, diff, code blocks, and system logs
        const rawLines = answer.split('\n').map(l => l.trim());
        const lines: string[] = [];
        let inCodeBlock = false;

        for (const l of rawLines) {
            if (l.startsWith('```')) {
                inCodeBlock = !inCodeBlock;
                continue;
            }
            if (inCodeBlock) continue;
            if (l.length < 15) continue;
            if (l.startsWith('#') || l.startsWith('* **Chunk')) continue;
            if (l.includes('Executed Command') || l.includes('Modified File:') || l.includes('Created File:') || l.includes('node -e')) continue;
            lines.push(l);
        }

        // Search for lines that mention the symbol or describe technical change
        const sym = symbol.toLowerCase();
        for (const line of lines) {
            const clean = line
                .replace(/^[-*•>\s]+/, '')
                .replace(/^(?:Sure|Here is|I have|Done|Great|Certainly|Okay|Let me|I will|We have completed|In this turn)[,\s]*/i, '')
                .replace(/\*\*/g, '')
                .replace(/`/g, '')
                .trim();

            if (clean.length < 15) continue;

            if (clean.toLowerCase().includes(sym)) {
                return clean.length > 120 ? clean.substring(0, 117) + '...' : clean;
            }
        }

        // Clean technical resolution sentence (skipping generic chatter)
        const bannedChatter = /^(?:we have completed|i will|let me|here is|certainly|sure|below is|done|i have|in this step|as requested)\b/i;
        for (const line of lines) {
            const clean = line
                .replace(/^[-*•>\s]+/, '')
                .replace(/\*\*/g, '')
                .trim();

            if (clean.length > 20 && !bannedChatter.test(clean) && !clean.toLowerCase().startsWith('code actions')) {
                return clean.length > 120 ? clean.substring(0, 117) + '...' : clean;
            }
        }

        return null;
    }

    private extractActionDetails(fa: FileActionItem, symbol: string): string {
        const intent = (fa.intent || '').trim();
        const isConversationalStory = /^(?:in\s+\w+|when\s+i|i\s+(?:asked|noticed|saw|tried|opened|think|dont|do not|have|want)|why\s+|how\s+|can\s+you|could\s+you|what\s+|where\s+|is\s+there)\b/i.test(intent);
        const isFiller = /^(?:continue|contnue|yes|no|ok|proceed|next|go ahead|do it|fix it|run|please|thanks?)\b/i.test(intent) || intent.length < 10;

        let actionDesc = '';
        if (fa.diffSummary) {
            const matchCounts = fa.diffSummary.match(/([+-]\d+\s+lines?(?:,\s*[+-]\d+\s+lines?)?)/i);
            if (matchCounts) {
                actionDesc = matchCounts[1];
            } else if (fa.linesAdded || fa.linesRemoved) {
                actionDesc = `+${fa.linesAdded || 0}, -${fa.linesRemoved || 0} lines`;
            }
        }

        const dateStr = fa.timestamp ? new Date(fa.timestamp).toLocaleDateString() : '';
        const dateTag = dateStr ? ` *(${dateStr})*` : '';

        // If intent is a clean imperative action or toolSummary (not conversational story), use it
        if (!isFiller && !isConversationalStory && intent.length >= 10 && intent.length <= 80 && !intent.includes('\n')) {
            return `• **${intent}** ${actionDesc ? `\`(${actionDesc})\`` : ''}${dateTag}`;
        }

        // Otherwise use clean deterministic symbol modification label
        const actionVerb = fa.action === 'created' ? 'Defined' : 'Updated';
        return `• **${actionVerb} logic in \`${symbol}\`** ${actionDesc ? `\`(${actionDesc})\`` : ''}${dateTag}`;
    }

    private getCleanRelPath(filePath: string): string {
        const norm = filePath.replace(/\\/g, '/');
        const wsFolder = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath.replace(/\\/g, '/');
        if (wsFolder && norm.startsWith(wsFolder)) {
            return norm.substring(wsFolder.length).replace(/^\/+/, '');
        }
        return path.basename(norm);
    }
}
