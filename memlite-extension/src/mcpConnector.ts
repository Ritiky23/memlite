import * as vscode from 'vscode';
import * as fs from 'fs';
import * as path from 'path';
import * as os from 'os';
import { execFileSync } from 'child_process';

interface McpTarget {
    id: string;
    label: string;
    configPath: string;
    detected: boolean;
    alreadyConnected: boolean;
}

function getHomeDir(): string {
    return os.homedir() || process.env.USERPROFILE || process.env.HOME || '';
}

function getClaudeDesktopConfigPath(homeDir: string): string {
    if (process.platform === 'win32') {
        const appData = process.env.APPDATA || path.join(homeDir, 'AppData', 'Roaming');
        return path.join(appData, 'Claude', 'claude_desktop_config.json');
    }
    if (process.platform === 'darwin') {
        return path.join(homeDir, 'Library', 'Application Support', 'Claude', 'claude_desktop_config.json');
    }
    return path.join(homeDir, '.config', 'Claude', 'claude_desktop_config.json');
}

function hasMemliteEntry(configPath: string): boolean {
    try {
        if (!fs.existsSync(configPath)) return false;
        const raw = fs.readFileSync(configPath, 'utf8');
        const parsed = JSON.parse(raw);
        return Boolean(parsed?.mcpServers?.memlite);
    } catch {
        return false;
    }
}

function discoverMcpTargets(): McpTarget[] {
    const homeDir = getHomeDir();
    const candidates = [
        {
            id: 'antigravity',
            label: 'Antigravity IDE',
            configPath: path.join(homeDir, '.gemini', 'antigravity', 'mcp_config.json'),
            probeDir: path.join(homeDir, '.gemini', 'antigravity'),
        },
        {
            id: 'cursor',
            label: 'Cursor IDE',
            configPath: path.join(homeDir, '.cursor', 'mcp.json'),
            probeDir: path.join(homeDir, '.cursor'),
        },
        {
            id: 'claude-code',
            label: 'Claude Code CLI',
            configPath: path.join(homeDir, '.claude.json'),
            probeDir: path.join(homeDir, '.claude'),
        },
        {
            id: 'claude-desktop',
            label: 'Claude Desktop',
            configPath: getClaudeDesktopConfigPath(homeDir),
            probeDir: path.dirname(getClaudeDesktopConfigPath(homeDir)),
        },
        {
            id: 'windsurf',
            label: 'Windsurf IDE',
            configPath: path.join(homeDir, '.codeium', 'windsurf', 'mcp_config.json'),
            probeDir: path.join(homeDir, '.codeium', 'windsurf'),
        },
    ];

    return candidates.map((c) => ({
        id: c.id,
        label: c.label,
        configPath: c.configPath,
        detected: fs.existsSync(c.configPath) || fs.existsSync(c.probeDir),
        alreadyConnected: hasMemliteEntry(c.configPath),
    }));
}

function canImportMemlite(pythonCmd: string): boolean {
    try {
        execFileSync(pythonCmd, ['-c', 'import memlite.mcp_server'], {
            stdio: 'ignore',
            timeout: 4000,
        });
        return true;
    } catch {
        return false;
    }
}

export function resolvePythonCommand(): { command: string; verified: boolean } {
    const workspaceRoot = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath;
    const isWin = process.platform === 'win32';
    const venvRel = isWin ? path.join('.venv', 'Scripts', 'python.exe') : path.join('.venv', 'bin', 'python');

    const candidates: string[] = [];
    if (workspaceRoot) {
        candidates.push(path.join(workspaceRoot, venvRel));
        candidates.push(path.join(path.dirname(workspaceRoot), venvRel));
    }
    candidates.push(isWin ? 'python' : 'python3', 'python');

    for (const candidate of candidates) {
        if (path.isAbsolute(candidate) && !fs.existsSync(candidate)) continue;
        if (canImportMemlite(candidate)) {
            return { command: candidate, verified: true };
        }
    }

    // Fallback to workspace venv if it exists even if check timed out, else system python
    if (workspaceRoot) {
        const localVenv = path.join(workspaceRoot, venvRel);
        if (fs.existsSync(localVenv)) return { command: localVenv, verified: false };
    }
    return { command: isWin ? 'python' : 'python3', verified: false };
}

function upsertMemliteConfig(configPath: string, pythonCmd: string): void {
    const dir = path.dirname(configPath);
    if (!fs.existsSync(dir)) {
        fs.mkdirSync(dir, { recursive: true });
    }

    let config: Record<string, any> = {};
    if (fs.existsSync(configPath)) {
        const raw = fs.readFileSync(configPath, 'utf8').trim();
        if (raw) {
            config = JSON.parse(raw);
        }
    }

    if (!config.mcpServers || typeof config.mcpServers !== 'object') {
        config.mcpServers = {};
    }

    config.mcpServers.memlite = {
        command: pythonCmd,
        args: ['-m', 'memlite.mcp_server'],
    };

    const tempPath = `${configPath}.memlite.tmp`;
    fs.writeFileSync(tempPath, JSON.stringify(config, null, 2) + '\n', 'utf8');
    fs.renameSync(tempPath, configPath);
}

const RULE_START = '<!-- MEMLITE_AUTO_CURATE_START -->';
const RULE_END = '<!-- MEMLITE_AUTO_CURATE_END -->';

const MEMLITE_RULE_BODY = `${RULE_START}
## MemLite Auto-Curation Rule
During normal coding conversations, you decide whether a turn produced lasting engineering value:
- **Save** when you make a bug fix, architectural choice, workaround, or user constraint by quietly calling MemLite's \`curate_memory\` MCP tool with \`title\`, \`description\`, \`category\`, \`files\`, \`symbols\`, \`tags\`, and \`project\`.
- **Skip** casual chat, greetings, or transient Q&A—do not pollute memory with noise.
${RULE_END}`;

function upsertMarkdownRule(filePath: string, headerPrefix: string = ''): void {
    const dir = path.dirname(filePath);
    if (!fs.existsSync(dir)) {
        fs.mkdirSync(dir, { recursive: true });
    }
    let existing = fs.existsSync(filePath) ? fs.readFileSync(filePath, 'utf8') : headerPrefix;
    const blockRegex = new RegExp(`${RULE_START}[\\s\\S]*?${RULE_END}`, 'm');
    if (blockRegex.test(existing)) {
        existing = existing.replace(blockRegex, MEMLITE_RULE_BODY);
    } else {
        const sep = existing.endsWith('\n') || existing === '' ? '' : '\n\n';
        existing = `${existing}${sep}${MEMLITE_RULE_BODY}\n`;
    }
    const tempPath = `${filePath}.memlite.tmp`;
    fs.writeFileSync(tempPath, existing, 'utf8');
    fs.renameSync(tempPath, filePath);
}

async function installAutoCurationRules(selectedTargets: McpTarget[]): Promise<string[]> {
    const workspaceRoot = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath;
    const homeDir = getHomeDir();
    const installed: string[] = [];

    for (const target of selectedTargets) {
        if (target.id === 'cursor' && workspaceRoot) {
            const mdcPath = path.join(workspaceRoot, '.cursor', 'rules', 'memlite.mdc');
            const frontmatter = `---\ndescription: MemLite automatic memory curation rule\nalwaysApply: true\n---\n\n`;
            upsertMarkdownRule(mdcPath, frontmatter);
            installed.push('Cursor (.cursor/rules/memlite.mdc)');
        } else if (target.id === 'claude-code' && workspaceRoot) {
            upsertMarkdownRule(path.join(workspaceRoot, 'CLAUDE.md'));
            installed.push('Claude Code (CLAUDE.md)');
        } else if (target.id === 'antigravity') {
            upsertMarkdownRule(path.join(homeDir, '.gemini', 'GEMINI.md'));
            installed.push('Antigravity (~/.gemini/GEMINI.md)');
        }
    }
    return installed;
}

/**
 * Prompts the user to select installed AI coding tools and wires up MemLite's MCP server config.
 */
export async function connectAiToolsCommand(): Promise<void> {
    const targets = discoverMcpTargets();
    const { command: detectedPython, verified } = resolvePythonCommand();

    const items: Array<vscode.QuickPickItem & { target: McpTarget }> = targets.map((target) => ({
        label: target.label,
        description: target.alreadyConnected
            ? '✅ Already connected (will refresh)'
            : target.detected
                ? '🟡 Detected — ready to connect'
                : '⚪ Not detected (creates config)',
        detail: target.configPath,
        picked: target.detected && !target.alreadyConnected,
        target,
    }));

    const selected = await vscode.window.showQuickPick(items, {
        canPickMany: true,
        title: '🔌 MemLite: Connect AI Tools (MCP)',
        placeHolder: 'Select the AI IDEs / CLIs to wire up MemLite MCP automatically',
    });

    if (!selected || selected.length === 0) return;

    let pythonCmd = detectedPython;
    if (!verified) {
        const custom = await vscode.window.showInputBox({
            title: 'Python executable with `memlite` installed',
            prompt: 'Could not auto-verify `import memlite.mcp_server`. Confirm or edit the Python path:',
            value: detectedPython,
            ignoreFocusOut: true,
        });
        if (!custom) return;
        pythonCmd = custom.trim();
    }

    const connected: string[] = [];
    const failed: string[] = [];

    for (const item of selected) {
        try {
            upsertMemliteConfig(item.target.configPath, pythonCmd);
            connected.push(item.target.label);
        } catch (err) {
            failed.push(`${item.target.label}: ${err instanceof Error ? err.message : String(err)}`);
        }
    }

    if (connected.length > 0) {
        const installRule = await vscode.window.showInformationMessage(
            `🧠 MemLite MCP connected for: ${connected.join(', ')}. Install the MemLite Auto-Curation Rule so your IDE LLM automatically saves crisp memories during chat?`,
            'Yes (Recommended)',
            'Skip'
        );
        if (installRule === 'Yes (Recommended)') {
            try {
                const rulePaths = await installAutoCurationRules(selected.map((s) => s.target));
                if (rulePaths.length > 0) {
                    vscode.window.showInformationMessage(
                        `✅ Installed MemLite Auto-Curation Rule for: ${rulePaths.join(', ')}`
                    );
                }
            } catch (err) {
                vscode.window.showWarningMessage(`MemLite rule install skipped: ${err instanceof Error ? err.message : String(err)}`);
            }
        }
    }
    if (failed.length > 0) {
        vscode.window.showErrorMessage(`MemLite MCP setup failed for: ${failed.join(' | ')}`);
    }
}
