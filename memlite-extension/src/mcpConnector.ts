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

function resolvePythonCommand(): { command: string; verified: boolean } {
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
        vscode.window.showInformationMessage(
            `🧠 MemLite MCP connected for: ${connected.join(', ')}. Restart those tools to load MemLite.`
        );
    }
    if (failed.length > 0) {
        vscode.window.showErrorMessage(`MemLite MCP setup failed for: ${failed.join(' | ')}`);
    }
}
