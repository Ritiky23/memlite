import * as vscode from 'vscode';
import { MemoryDatabase, MemoryNode } from './database';
import { PythonBridgeClient } from './pythonBridge';

interface CuratedFact {
    fact: string;
    category: 'Architecture' | 'BugFix' | 'CodeDecision' | 'Workaround';
    files?: string[];
    symbols?: string[];
}

const CURATOR_SYSTEM_PROMPT = `You are the MemLite Background Memory Curator.
Given raw IDE coding conversation turns, extract ONLY durable, crisp 1-sentence engineering facts (bug fixes, architectural decisions, workarounds, or constraints).
STRICT RULES:
- Ignore greetings, "how do I test?", confirmations, and transient debugging chatter.
- Return ONLY valid JSON: {"facts": [{"fact": "...", "category": "BugFix|Architecture|CodeDecision|Workaround", "files": ["..."], "symbols": ["..."]}]}
- If there is no durable engineering fact, return {"facts": []}.`;

async function selectIdeLanguageModel(): Promise<any | null> {
    const lmApi = (vscode as any).lm;
    if (!lmApi || typeof lmApi.selectChatModels !== 'function') {
        return null;
    }

    try {
        const preferred = await lmApi.selectChatModels({ family: 'gpt-4o-mini' });
        if (Array.isArray(preferred) && preferred.length > 0) return preferred[0];

        const anyModels = await lmApi.selectChatModels({});
        if (Array.isArray(anyModels) && anyModels.length > 0) return anyModels[0];
    } catch {
        // IDE does not expose vscode.lm (e.g. Cursor / Antigravity)
    }
    return null;
}

function parseCuratedFacts(rawText: string): CuratedFact[] {
    const start = rawText.indexOf('{');
    const end = rawText.lastIndexOf('}');
    if (start < 0 || end <= start) return [];

    try {
        const parsed = JSON.parse(rawText.slice(start, end + 1));
        if (!Array.isArray(parsed?.facts)) return [];
        return parsed.facts.filter(
            (f: any) => typeof f?.fact === 'string' && f.fact.trim().length > 10
        );
    } catch {
        return [];
    }
}

/**
 * Tier 1: Uses VS Code's native `vscode.lm` API (zero external API keys) to distill
 * a raw coding turn into crisp engineering facts stored in `memlite.db`.
 * Returns `null` if `vscode.lm` is unavailable in the current IDE host.
 */
export async function curateTurnsWithIdeLm(
    turns: Array<{ stepKey: string; question: string; answer: string; files: string[]; symbols: string[]; project: string }>,
    pythonBridge: PythonBridgeClient
): Promise<number | null> {
    const model = await selectIdeLanguageModel();
    if (!model) return null;

    const lmMsgCtor = (vscode as any).LanguageModelChatMessage;
    if (!lmMsgCtor?.User) return null;

    const payload = turns.map((t) => ({
        files: t.files.slice(0, 5),
        symbols: t.symbols.slice(0, 8),
        question: t.question.slice(0, 300),
        answer: t.answer.slice(0, 900),
    }));

    const prompt = `${CURATOR_SYSTEM_PROMPT}\n\nTurns:\n${JSON.stringify(payload)}`;
    const cts = new vscode.CancellationTokenSource();
    try {
        const response = await model.sendRequest([lmMsgCtor.User(prompt)], {}, cts.token);
        let fullText = '';
        for await (const chunk of response.text) {
            fullText += chunk;
        }
        const facts = parseCuratedFacts(fullText);
        let saved = 0;
        const primaryProject = turns[0]?.project || 'ALL';
        const stepKey = turns.length === 1 ? `curated_${turns[0].stepKey}` : undefined;

        for (const item of facts) {
            const ok = await pythonBridge.curateFact({
                fact: item.fact,
                category: item.category || 'CodeDecision',
                files: item.files?.length ? item.files : (turns[0]?.files || []),
                symbols: item.symbols?.length ? item.symbols : (turns[0]?.symbols || []),
                project: primaryProject,
                stepKey,
            });
            if (ok) saved++;
        }
        return saved;
    } catch {
        return null;
    } finally {
        cts.dispose();
    }
}

/**
 * Command: `MemLite: Curate & Clean Memory`
 * - Tier 1: Uses `vscode.lm` automatically when exposed by the IDE.
 * - Tier 2: On Cursor/Antigravity (where `vscode.lm` is hidden), stages a compact
 *   curation prompt to AI chat instructing the IDE agent to call `curate_memory` via MCP.
 */
export async function curateMemoryCommand(
    db: MemoryDatabase,
    pythonBridge: PythonBridgeClient,
    stageToChat: (text: string, prefix?: string) => Promise<void>,
    currentProject: string
): Promise<void> {
    const purged = await pythonBridge.purgeNoise();

    const nodes = db.getGraphData().nodes as MemoryNode[];
    const recent = nodes
        .filter((n) => {
            if (currentProject !== 'ALL' && n.project && n.project !== 'ALL' && n.project !== currentProject) {
                return false;
            }
            return n.contextType === 'decision' || n.contextType === 'code_change';
        })
        .slice(-8);

    if (recent.length === 0) {
        vscode.window.showInformationMessage(
            `🧠 MemLite: Cleaned ${purged} noisy chat entries. No recent engineering turns to curate.`
        );
        return;
    }

    const turns = recent.map((n) => ({
        stepKey: `${n.conversationId || 'hist'}_${n.stepIndex ?? n.id}`,
        question: n.question || '',
        answer: n.answer || '',
        files: n.filesTouched || (n.fileRef ? [n.fileRef] : []),
        symbols: n.symbols || [],
        project: n.project || currentProject,
    }));

    // Tier 1: Automatic IDE LLM curation via vscode.lm
    const lmCount = await curateTurnsWithIdeLm(turns, pythonBridge);
    if (lmCount !== null) {
        vscode.window.showInformationMessage(
            `🧠 MemLite: Curated ${lmCount} crisp facts via IDE LLM (and archived ${purged} noisy entries).`
        );
        return;
    }

    // Tier 2: Stage compact MCP curation prompt for Cursor / Antigravity / Claude agent
    const compactTurns = turns.slice(-5).map((t, i) =>
        `[${i + 1}] Files: ${t.files.slice(0, 3).join(', ') || 'n/a'} | Q: ${t.question.slice(0, 120).replace(/\s+/g, ' ')} | A: ${t.answer.slice(0, 240).replace(/\s+/g, ' ')}`
    ).join('\n');

    const agentPrompt = [
        `Please curate these recent ${currentProject} work items into crisp 1-sentence engineering facts by calling MemLite's \`curate_memory\` MCP tool (skip any testing/chatter):`,
        compactTurns,
    ].join('\n\n');

    await stageToChat(agentPrompt, `🧠 MemLite Curator (purged ${purged} noise)`);
}
