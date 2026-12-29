import * as vscode from 'vscode';
import * as path from 'path';
import * as fs from 'fs';
import * as os from 'os';
import { MemoryDatabase } from './database';
import { TranscriptWatcher } from './watcher';
import { MemoryGraphWebviewProvider } from './webview';
import { MemLiteCodeLensProvider, MemLiteHoverProvider } from './codelens';
import { connectAiToolsCommand } from './mcpConnector';
import { copyScopedContextCommand } from './scopedContext';
import { PythonBridgeClient } from './pythonBridge';
import { curateMemoryCommand } from './curator';
import { MemLiteInvariantDiagnostics, MemLiteInvariantCodeActionProvider } from './invariantDiagnostics';

let watcher: TranscriptWatcher | null = null;
let activePanel: vscode.WebviewPanel | undefined = undefined;
let dbInstance: MemoryDatabase | null = null;
let codeLensProviderInstance: MemLiteCodeLensProvider | null = null;
let pythonBridgeInstance: PythonBridgeClient | null = null;

export function getCurrentWorkspaceProject(): string {
    const root = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath;
    if (!root) return 'ALL';
    const norm = root.replace(/\\/g, '/');
    if (norm.includes('godseye_frontend/client') || norm.includes('/client')) return 'client';
    if (norm.includes('My_Dream/memlite') || norm.includes('/memlite')) return 'memlite';
    if (norm.includes('CM/optimus') || norm.includes('/optimus')) return 'optimus';
    const base = path.basename(norm);
    return (base && base !== 'src' && base !== 'workspace') ? base : 'ALL';
}

export function activate(context: vscode.ExtensionContext) {
    console.log('MemLite: Extension is now active!');

    // Unified master storage in ~/.memlite so ALL windows, workspaces & IDEs share one central database
    const homeDir = os.homedir() || process.env.USERPROFILE || process.env.HOME || '';
    const masterDbPath = path.join(homeDir, '.memlite');
    if (!fs.existsSync(masterDbPath)) {
        try { fs.mkdirSync(masterDbPath, { recursive: true }); } catch (e) {}
    }
    const db = new MemoryDatabase(masterDbPath);
    dbInstance = db;

    // Auto-migrate from any previous legacy storage once in background without blocking startup
    const migrationMarker = path.join(masterDbPath, '.migrated');
    if (!fs.existsSync(migrationMarker)) {
        setTimeout(() => {
            try {
                if (context.globalStorageUri && fs.existsSync(context.globalStorageUri.fsPath)) {
                    const legacyGlobal = path.join(context.globalStorageUri.fsPath, 'memlite_db.json');
                    if (fs.existsSync(legacyGlobal)) db.mergeFrom(legacyGlobal);
                }
                if (context.storageUri && fs.existsSync(context.storageUri.fsPath)) {
                    const localDbPath = path.join(context.storageUri.fsPath, 'memlite_db.json');
                    if (fs.existsSync(localDbPath)) db.mergeFrom(localDbPath);
                }
                fs.writeFileSync(migrationMarker, new Date().toISOString(), 'utf8');
            } catch (e) {
                console.error("MemLite: Error during storage migration:", e);
            }
        }, 1000);
    }

    const workspaceRoot = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath;
    const pythonBridge = new PythonBridgeClient();
    pythonBridgeInstance = pythonBridge;

    // One-time background sync of legacy JSON decisions into unified ~/.memlite/memlite.db (project-balanced)
    const sqliteMigrationMarker = path.join(masterDbPath, '.sqlite_migrated_v2');
    if (!fs.existsSync(sqliteMigrationMarker)) {
        setTimeout(() => {
            const jsonDbFile = path.join(masterDbPath, 'memlite_db.json');
            void pythonBridge.purgeNoise().then(() =>
                pythonBridge.migrateJson(jsonDbFile, 250)
            ).then((res) => {
                if (res) {
                    try { fs.writeFileSync(sqliteMigrationMarker, new Date().toISOString(), 'utf8'); } catch (_) {}
                }
            });
        }, 4000);
    }

    // Periodic episodic forgetting/decay cleanup in background
    setTimeout(() => {
        void pythonBridge.consolidate();
    }, 10000);

    // Initialize and start log watcher
    watcher = new TranscriptWatcher(db, workspaceRoot, pythonBridge);
    watcher.start();

    // Register CodeLens and Hover Providers for Institutional Memory ("Why does this code exist?")
    const supportedLanguages: vscode.DocumentSelector = [
        { scheme: 'file', language: 'typescript' },
        { scheme: 'file', language: 'javascript' },
        { scheme: 'file', language: 'typescriptreact' },
        { scheme: 'file', language: 'javascriptreact' },
        { scheme: 'file', language: 'python' },
        { scheme: 'file', language: 'go' },
        { scheme: 'file', language: 'rust' }
    ];

    const codeLensProvider = new MemLiteCodeLensProvider(db);
    codeLensProviderInstance = codeLensProvider;
    context.subscriptions.push(
        vscode.languages.registerCodeLensProvider(supportedLanguages, codeLensProvider)
    );

    const hoverProvider = new MemLiteHoverProvider(db);
    context.subscriptions.push(
        vscode.languages.registerHoverProvider(supportedLanguages, hoverProvider)
    );

    // Sync shared repo rules (<workspace>/.memlite/rules.json) into live invariants & squiggles
    const syncRepoRulesPaths = () => {
        const paths = (vscode.workspace.workspaceFolders || []).map((f) =>
            path.join(f.uri.fsPath, '.memlite', 'rules.json')
        );
        db.setRepoRulesPaths(paths);
    };
    syncRepoRulesPaths();
    const rulesWatcher = vscode.workspace.createFileSystemWatcher('**/.memlite/rules.json');
    rulesWatcher.onDidChange(() => syncRepoRulesPaths());
    rulesWatcher.onDidCreate(() => syncRepoRulesPaths());
    rulesWatcher.onDidDelete(() => syncRepoRulesPaths());
    context.subscriptions.push(
        rulesWatcher,
        vscode.workspace.onDidChangeWorkspaceFolders(() => syncRepoRulesPaths())
    );

    // Live Invariant Squiggles ("ESLint for AI Code")
    const invariantDiagnostics = new MemLiteInvariantDiagnostics(db);
    context.subscriptions.push(invariantDiagnostics);
    context.subscriptions.push(
        vscode.languages.registerCodeActionsProvider(
            supportedLanguages,
            new MemLiteInvariantCodeActionProvider(),
            { providedCodeActionKinds: [vscode.CodeActionKind.QuickFix] }
        )
    );
    context.subscriptions.push(
        vscode.commands.registerCommand('memlite.copyDiagnosticInvariant', async (message: string) => {
            await stageContextToChat(
                `Please fix this violation:\n${message}`,
                'MemLite Invariant'
            );
        })
    );
    context.subscriptions.push(
        vscode.commands.registerCommand('memlite.ignoreDiagnosticLine', async (uri: vscode.Uri, line: number) => {
            const doc = await vscode.workspace.openTextDocument(uri);
            const targetLine = doc.lineAt(line);
            const commentPrefix = doc.fileName.endsWith('.py') ? '# memlite-ignore' : '// memlite-ignore';
            const edit = new vscode.WorkspaceEdit();
            edit.insert(uri, targetLine.range.end, ` ${commentPrefix}`);
            await vscode.workspace.applyEdit(edit);
        }),
        vscode.commands.registerCommand('memlite.initRepoRules', async () => {
            const folders = vscode.workspace.workspaceFolders;
            if (!folders || folders.length === 0) {
                vscode.window.showWarningMessage('MemLite: Open a workspace folder first to create .memlite/rules.json.');
                return;
            }
            const targetFolder = folders[0].uri.fsPath;
            const rulesDir = path.join(targetFolder, '.memlite');
            const rulesPath = path.join(rulesDir, 'rules.json');
            if (!fs.existsSync(rulesPath)) {
                fs.mkdirSync(rulesDir, { recursive: true });
                const starter = {
                    version: 1,
                    rules: [
                        {
                            id: 'no-raw-fetch',
                            content: 'Use apiClient instead of fetch',
                            pattern: '\\bfetch\\(',
                            files: ['src/**/*.ts', 'src/**/*.js'],
                            severity: 'warning',
                            status: 'ACTIVE'
                        }
                    ]
                };
                fs.writeFileSync(rulesPath, JSON.stringify(starter, null, 2) + '\n', 'utf8');
                syncRepoRulesPaths();
            }
            const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(rulesPath));
            await vscode.window.showTextDocument(doc);
        })
    );

    // Command to inspect why a symbol exists and view all linked decisions
    context.subscriptions.push(
        vscode.commands.registerCommand('memlite.explainSymbol', async (symbol: string, filePath: string, memories?: any[], fileActions?: any[], invariants?: any[]) => {
            const mems = memories || db.getMemoriesForSymbol(symbol);
            const acts = fileActions || db.getFileActionsForSymbol(symbol);
            const invs = invariants || db.getInvariantsForFileOrSymbol(filePath, [symbol]);

            let summary = `# 🧠 MemLite: Why '${symbol}' Exists\n\n`;
            summary += `**File:** \`${filePath}\`\n\n`;

            if (invs.length > 0) {
                summary += `## 🔒 Active Invariants & Negative Constraints\n`;
                invs.forEach((inv: any) => {
                    summary += `- **[${inv.ruleType}]** ${inv.content} *(Scope: \`${inv.scope}\`)*\n`;
                });
                summary += `\n`;
            }

            if (mems.length > 0) {
                summary += `## 💡 Historical Decisions & Context\n`;
                mems.forEach((m: any) => {
                    const date = m.timestamp ? new Date(m.timestamp).toLocaleString() : 'Past Session';
                    summary += `### ${m.question}\n*Recorded: ${date}*\n\n${m.answer}\n\n---\n`;
                });
            }

            if (acts.length > 0) {
                summary += `## 🛠️ Code Modification History\n`;
                acts.forEach((a: any) => {
                    summary += `- **Step ${a.stepIndex} [${a.action.toUpperCase()}]:** "${a.intent}"\n`;
                    if (a.diffSummary) summary += `  ${a.diffSummary}\n`;
                });
            }

            const doc = await vscode.workspace.openTextDocument({
                content: summary,
                language: 'markdown'
            });
            await vscode.window.showTextDocument(doc, vscode.ViewColumn.Beside, true);
        })
    );

    // Register sidebar Webview View
    const provider = new MemoryGraphWebviewProvider(context.extensionUri, db);
    context.subscriptions.push(
        vscode.window.registerWebviewViewProvider(
            MemoryGraphWebviewProvider.viewType,
            provider
        )
    );

    // Command to refresh the visualizer graph
    context.subscriptions.push(
        vscode.commands.registerCommand('memlite.refreshGraphView', () => {
            provider.refresh();
            if (codeLensProviderInstance) {
                codeLensProviderInstance.refresh();
            }
            if (activePanel) {
                activePanel.webview.postMessage({
                    type: 'updateGraph',
                    data: db.getGraphData(),
                    currentProject: getCurrentWorkspaceProject()
                });
            }
        })
    );

    // Command to open the visual graph inside a large editor tab (Wow experience)
    context.subscriptions.push(
        vscode.commands.registerCommand('memlite.showGraph', () => {
            const panel = vscode.window.createWebviewPanel(
                'memliteLargeGraph',
                '🧠 MemLite Neural Map',
                vscode.ViewColumn.One,
                {
                    enableScripts: true,
                    localResourceRoots: [context.extensionUri]
                }
            );

            activePanel = panel;
            panel.onDidDispose(() => {
                if (activePanel === panel) {
                    activePanel = undefined;
                }
            });

            // Re-use same HTML provider logic
            const htmlPath = vscode.Uri.joinPath(context.extensionUri, 'media', 'graph.html');
            let htmlContent = fs.readFileSync(htmlPath.fsPath, 'utf8');
            const cssUri = panel.webview.asWebviewUri(vscode.Uri.joinPath(context.extensionUri, 'media', 'graph.css'));
            const jsUri = panel.webview.asWebviewUri(vscode.Uri.joinPath(context.extensionUri, 'media', 'graph.js'));
            htmlContent = htmlContent.replace('${cssUri}', cssUri.toString());
            htmlContent = htmlContent.replace('${jsUri}', jsUri.toString());
            
            panel.webview.html = htmlContent;

            // Handle communication in the large webview tab
            panel.webview.onDidReceiveMessage(async (message) => {
                switch (message.type) {
                    case 'ready':
                        panel.webview.postMessage({
                            type: 'updateGraph',
                            data: db.getGraphData(),
                            currentProject: getCurrentWorkspaceProject()
                        });
                        break;
                    case 'deleteNode':
                        const confirm = await vscode.window.showWarningMessage(
                            "Are you sure you want to delete this memory node?",
                            "Yes, Delete",
                            "Cancel"
                        );
                        if (confirm === "Yes, Delete") {
                            db.deleteRecord(message.nodeId);
                            panel.webview.postMessage({
                                type: 'updateGraph',
                                data: db.getGraphData()
                            });
                            provider.refresh();
                            vscode.window.showInformationMessage(`MemLite: Node deleted.`);
                        }
                        break;
                    case 'passContext':
                        const promptContext = compileContextBlock(message.text, message.answer, message.connected);
                        await stageContextToChat(promptContext, "🧠 MemLite");
                        break;
                    case 'copyClipboard':
                        await vscode.env.clipboard.writeText(message.text);
                        vscode.window.showInformationMessage("🧠 MemLite: Copied combined context to clipboard!");
                        break;
                    case 'exportContextFile':
                        await vscode.commands.executeCommand('memlite.exportContextFile', message.items);
                        break;
                    case 'addInvariant':
                        db.addInvariant(message.content, message.ruleType, message.scope);
                        provider.refresh();
                        panel.webview.postMessage({ type: 'updateGraph', data: db.getGraphData() });
                        vscode.window.showInformationMessage(`🔒 MemLite: Invariant Rule added!`);
                        break;
                    case 'revokeInvariant':
                        db.revokeInvariant(message.ruleId, message.reason);
                        provider.refresh();
                        panel.webview.postMessage({ type: 'updateGraph', data: db.getGraphData() });
                        vscode.window.showInformationMessage(`🔓 MemLite: Invariant Rule revoked!`);
                        break;
                    case 'rehydrateAgent':
                        const root = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath || process.cwd();
                        const capsule = db.generateRehydrateCapsule(root);
                        const contextPath = path.join(root, '.memlite_context.md');
                        try {
                            fs.writeFileSync(contextPath, capsule, 'utf8');
                            const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(contextPath));
                            await vscode.window.showTextDocument(doc, vscode.ViewColumn.Beside, false);
                            await stageContextToChat(capsule, "MemLite");
                        } catch (e) {
                            vscode.window.showErrorMessage(`MemLite: Failed to write context capsule: ${e}`);
                        }
                        break;
                    case 'clearDatabase':
                        await vscode.commands.executeCommand('memlite.clearDatabase');
                        break;
                    case 'pruneForeign':
                        await vscode.commands.executeCommand('memlite.pruneForeignMemories');
                        break;
                    case 'renameSession':
                        if (message.conversationId) {
                            db.renameSession(message.conversationId, message.newTitle, message.newProject);
                            provider.refresh();
                            if (activePanel) {
                                activePanel.webview.postMessage({
                                    type: 'updateGraph',
                                    data: db.getGraphData()
                                });
                            }
                            vscode.window.showInformationMessage(`MemLite: Session updated.`);
                        }
                        break;
                    case 'addRecord':
                        db.addRecord(
                            message.question,
                            message.answer || '',
                            message.project || 'General',
                            message.fileRef,
                            message.tags || [],
                            message.conversationId || `manual_${Date.now()}`,
                            1
                        );
                        provider.refresh();
                        if (activePanel) {
                            activePanel.webview.postMessage({ type: 'updateGraph', data: db.getGraphData() });
                        }
                        vscode.window.showInformationMessage(`🧠 MemLite: Memory added successfully!`);
                        break;
                    case 'createRelation':
                        db.addRelationship(message.source, message.target, message.relationType || 'SIMILAR');
                        provider.refresh();
                        if (activePanel) {
                            activePanel.webview.postMessage({ type: 'updateGraph', data: db.getGraphData() });
                        }
                        break;
                    case 'deleteRelation':
                        db.deleteRelationship(message.source, message.target);
                        provider.refresh();
                        if (activePanel) {
                            activePanel.webview.postMessage({ type: 'updateGraph', data: db.getGraphData() });
                        }
                        break;
                    case 'openFile':
                        if (message.filePath) {
                            try {
                                const root = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath || '';
                                let targetPath = message.filePath;
                                if (!path.isAbsolute(targetPath) && root) {
                                    targetPath = path.join(root, targetPath);
                                }
                                if (fs.existsSync(targetPath)) {
                                    const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(targetPath));
                                    await vscode.window.showTextDocument(doc, { preview: true });
                                } else {
                                    vscode.window.showWarningMessage(`MemLite: File not found: ${message.filePath}`);
                                }
                            } catch (e) {
                                vscode.window.showErrorMessage(`MemLite: Failed to open file: ${e}`);
                            }
                        }
                        break;
                }
            });
        })
    );

    // Command: Export Memory Database
    context.subscriptions.push(
        vscode.commands.registerCommand('memlite.exportDatabase', async () => {
            const fileUri = await vscode.window.showSaveDialog({
                defaultUri: vscode.Uri.file(path.join(process.cwd(), 'memlite-backup.json')),
                filters: { 'JSON Files': ['json'] },
                title: 'Export MemLite Memory File'
            });

            if (fileUri) {
                const success = db.exportDB(fileUri.fsPath);
                if (success) {
                    vscode.window.showInformationMessage(`MemLite: Memory exported to ${path.basename(fileUri.fsPath)}`);
                } else {
                    vscode.window.showErrorMessage('MemLite: Database export failed.');
                }
            }
        })
    );

    // Command: Import Memory Database
    context.subscriptions.push(
        vscode.commands.registerCommand('memlite.importDatabase', async () => {
            const fileUri = await vscode.window.showOpenDialog({
                canSelectFiles: true,
                canSelectFolders: false,
                canSelectMany: false,
                filters: { 'JSON Files': ['json'] },
                title: 'Import MemLite Memory File'
            });

            if (fileUri && fileUri.length > 0) {
                const success = db.importDB(fileUri[0].fsPath);
                if (success) {
                    provider.refresh();
                    vscode.window.showInformationMessage('MemLite: Memory database restored successfully!');
                } else {
                    vscode.window.showErrorMessage('MemLite: Import failed. Please verify memory schema JSON.');
                }
            }
        })
    );

    // Command: Clear Database
    context.subscriptions.push(
        vscode.commands.registerCommand('memlite.clearDatabase', async () => {
            const choice = await vscode.window.showWarningMessage(
                'CAUTION: Are you sure you want to permanently clear all MemLite memories?',
                'Yes, delete everything',
                'Cancel'
            );

            if (choice === 'Yes, delete everything') {
                db.clearDB();
                provider.refresh();
                if (activePanel) {
                    activePanel.webview.postMessage({ type: 'updateGraph', data: db.getGraphData() });
                }
                vscode.window.showInformationMessage('MemLite: All memories cleared.');
            }
        })
    );

    // Command: Prune Foreign & Stale Project Memories
    context.subscriptions.push(
        vscode.commands.registerCommand('memlite.pruneForeignMemories', () => {
            const root = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath;
            if (!root) {
                vscode.window.showWarningMessage('MemLite: No active workspace folder found.');
                return;
            }
            const { removedNodes, removedActions } = db.pruneForeignRecords(root);
            provider.refresh();
            if (activePanel) {
                activePanel.webview.postMessage({ type: 'updateGraph', data: db.getGraphData() });
            }
            vscode.window.showInformationMessage(`MemLite: Pruned ${removedNodes} foreign memories and ${removedActions} foreign file actions.`);
        })
    );

    // Command: Export compiled context items to a workspace Markdown file (.memlite_context.md)
    context.subscriptions.push(
        vscode.commands.registerCommand('memlite.exportContextFile', async (items: any[]) => {
            await handleExportContextFile(items);
        })
    );

    // Command: 1-Click MCP Auto-Connect for Antigravity, Cursor, Claude, Windsurf
    context.subscriptions.push(
        vscode.commands.registerCommand('memlite.connectAiTools', async () => {
            await connectAiToolsCommand();
        })
    );

    // Command: Instant Scoped Context Capsule (Alt+Shift+M) for current file & symbol
    context.subscriptions.push(
        vscode.commands.registerCommand('memlite.copyScopedContext', async () => {
            await copyScopedContextCommand(
                db,
                stageContextToChat,
                pythonBridgeInstance ?? undefined,
                getCurrentWorkspaceProject()
            );
        })
    );

    // Command: Curate & Clean Memory (Tier 1 vscode.lm -> Tier 2 MCP Agent)
    context.subscriptions.push(
        vscode.commands.registerCommand('memlite.curateMemory', async () => {
            await curateMemoryCommand(
                db,
                pythonBridge,
                stageContextToChat,
                getCurrentWorkspaceProject()
            );
        })
    );

    // Status Bar shortcut for 1-click scoped context injection
    const statusBarItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 100);
    statusBarItem.command = 'memlite.copyScopedContext';
    statusBarItem.text = 'MemLite Context';
    statusBarItem.tooltip = 'Copy scoped MemLite context for current file & symbol (Alt+Shift+M)';
    statusBarItem.show();
    context.subscriptions.push(statusBarItem);
}

function compileContextBlock(text: string, answer: string, connected: { question: string; answer: string }[]): string {
    let block = `--- MEMLITE CONTEXT ---\n`;
    if (connected && connected.length > 0) {
        block += `Related Past Conversations:\n`;
        connected.forEach((c, idx) => {
            block += `[${idx + 1}] Q: "${c.question}"\n    A: "${c.answer}"\n\n`;
        });
        block += `-----------------------\n`;
    }
    block += `Selected Reference Q&A:\n`;
    block += `Question: "${text}"\nAnswer: "${answer}"\n`;
    block += `-----------------------`;
    return block;
}

async function handleExportContextFile(items: any[]) {
    if (!items || items.length === 0) {
        vscode.window.showWarningMessage("MemLite: Context cart is empty. Pin some nodes first!");
        return;
    }

    const workspaceFolders = vscode.workspace.workspaceFolders;
    if (!workspaceFolders || workspaceFolders.length === 0) {
        vscode.window.showErrorMessage("MemLite: No active workspace folder. Open a folder to write `.memlite_context.md`.");
        return;
    }
    const rootPath = workspaceFolders[0].uri.fsPath;
    const contextFilePath = path.join(rootPath, '.memlite_context.md');

    // Compile beautiful markdown reference
    let md = `# 🧠 MemLite: Compiled Chat Context Reference\n\n`;
    md += `This file contains the context, code snippets, and Q&A steps you compiled from your previous conversations.\n`;
    md += `**Reference this file in your current Copilot/Codex/Gemini prompt** (e.g. type \`#file:.memlite_context.md\` or drag this file in) to pass the entire context instantly.\n\n`;
    md += `---\n\n`;

    items.forEach((item, index) => {
        const title = item.question.replace(/\n/g, ' ').substring(0, 50).trim();
        md += `## 💬 Step ${index + 1}: ${title}${item.question.length > 50 ? '...' : ''}\n`;
        md += `* **Question:** ${item.question}\n`;
        md += `* **Answer & Code Changes:**\n\n${item.answer}\n\n`;
        md += `---\n\n`;
    });

    try {
        fs.writeFileSync(contextFilePath, md, 'utf8');

        // Add to gitignore automatically to keep git logs clean
        const gitignorePath = path.join(rootPath, '.gitignore');
        if (fs.existsSync(gitignorePath)) {
            let gitignoreContent = fs.readFileSync(gitignorePath, 'utf8');
            if (!gitignoreContent.includes('.memlite_context.md')) {
                const suffix = gitignoreContent.endsWith('\n') ? '' : '\n';
                fs.appendFileSync(gitignorePath, `${suffix}.memlite_context.md\n`, 'utf8');
            }
        }

        // Open the document side-by-side
        const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(contextFilePath));
        await vscode.window.showTextDocument(doc, vscode.ViewColumn.Beside, false);
        vscode.window.showInformationMessage("🧠 MemLite: Workspace `.memlite_context.md` successfully updated!");
    } catch (e) {
        vscode.window.showErrorMessage(`MemLite: Failed to write context file: ${e}`);
    }
}

export async function stageContextToChat(contextText: string, notificationPrefix: string = "🧠 MemLite") {
    // 1. Always write to clipboard for instant Ctrl+V / Cmd+V
    await vscode.env.clipboard.writeText(contextText);

    let stagedDirectly = false;
    try {
        // Try opening VS Code / Copilot / Gemini chat view with query staged
        await vscode.commands.executeCommand('workbench.action.chat.open', { query: contextText });
        stagedDirectly = true;
    } catch (e1) {
        try {
            await vscode.commands.executeCommand('workbench.action.quickchat.open', { query: contextText });
            stagedDirectly = true;
        } catch (e2) {
            // Fallback: clipboard ready
        }
    }

    if (stagedDirectly) {
        vscode.window.showInformationMessage(
            `${notificationPrefix}: Staged context directly to AI Chatbox & copied to clipboard!`
        );
    } else {
        vscode.window.showInformationMessage(
            `${notificationPrefix}: Context copied to clipboard! Paste (Ctrl+V) directly into your AI chat.`
        );
    }
}

export function deactivate() {
    if (watcher) {
        watcher.stop();
    }
    if (pythonBridgeInstance) {
        pythonBridgeInstance.stop();
    }
    if (dbInstance) {
        dbInstance.flush();
        dbInstance.close();
    }
    console.log('MemLite: Extension is deactivated.');
}
