"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { Mic } from "lucide-react";
import { agentsApi, assistantApi, AssistantDefaults as Defaults, DefaultAgent } from "@/lib/api";

function about(agent: DefaultAgent | null) {
    if (!agent) return "No agent chosen.";
    const model = agent.purpose ? `${agent.purpose}, first choice ${agent.provider}/${agent.model}` : `${agent.provider}/${agent.model}`;
    return `${model}. ${agent.private ? "Stays on this Mac." : "May use cloud models."}`;
}

/** Which agent answers typed messages and which one answers voice. */
export default function AssistantDefaults() {
    const [defaults, setDefaults] = useState<Defaults | null>(null);
    const [agents, setAgents] = useState<{ id: string; name: string; execution_profile?: string }[]>([]);
    const [error, setError] = useState("");

    useEffect(() => {
        assistantApi.get().then(setDefaults).catch(e => setError(String(e.message || e)));
        agentsApi.list().then(list => setAgents(list as any)).catch(() => {});
    }, []);

    async function change(update: Parameters<typeof assistantApi.set>[0]) {
        setError("");
        try {
            setDefaults(await assistantApi.set(update));
        } catch (e: any) {
            setError(e.message || "This couldn't be saved.");
        }
    }

    if (!defaults) return error ? <p className="text-sm text-red-500">{error}</p> : null;

    const where = (way: "typed" | "voice", agent: DefaultAgent | null) => (
        <div role="radiogroup" aria-label="Where it is answered" className="inline-flex rounded-lg border border-gray-300 dark:border-gray-600 overflow-hidden mb-2">
            {(["local", "cloud"] as const).map(side => {
                const on = !!agent && agent.private === (side === "local");
                const possible = !!defaults.choices[way][side] && (side === "local" || way === "typed" || defaults.voice_cloud_allowed);
                return (
                    <button key={side} type="button" role="radio" aria-checked={on} disabled={!on && !possible}
                        onClick={() => !on && change({ [`${way}_where`]: side })}
                        className={`px-3 py-2 text-sm disabled:opacity-40 ${on ? "bg-stone-700 text-white" : "text-gray-700 dark:text-gray-300"}`}>
                        {side === "local" ? "On this Mac" : "Cloud"}
                    </button>
                );
            })}
        </div>
    );
    const row = (label: string, agent: DefaultAgent | null, field: "typed_agent_id" | "voice_agent_id", choices: typeof agents) => (
        <div>
            <label htmlFor={field} className="block text-sm font-medium text-gray-900 dark:text-white mb-1">{label}</label>
            <div>{where(field === "typed_agent_id" ? "typed" : "voice", agent)}</div>
            <select id={field} className="input text-sm" value={agent?.agent_id ?? ""} onChange={e => change({ [field]: e.target.value })}>
                {!agent && <option value="">Choose an agent</option>}
                {choices.map(a => <option key={a.id} value={a.id}>{a.name}</option>)}
            </select>
            <p className="text-xs text-gray-500 dark:text-gray-400 mt-1">{about(agent)}</p>
        </div>
    );
    const forVoice = agents.filter(a => defaults.voice_cloud_allowed || a.id === defaults.voice?.agent_id
        || (a.execution_profile ?? "standard") !== "standard");

    return (
        <div className="glass-card p-6 space-y-4">
            <h2 className="text-lg font-semibold text-gray-900 dark:text-white flex items-center gap-2">
                <Mic className="w-5 h-5 text-amber-500" />
                Assistant
            </h2>
            {row("Typed messages", defaults.typed, "typed_agent_id", agents)}
            {row("Voice", defaults.voice, "voice_agent_id", forVoice)}
            <label className="flex items-start gap-2 cursor-pointer">
                <input type="checkbox" className="w-4 h-4 mt-0.5 rounded accent-stone-600" checked={defaults.voice_cloud_allowed}
                    onChange={e => change({ voice_cloud_allowed: e.target.checked })} />
                <span className="text-sm text-gray-700 dark:text-gray-300">
                    Allow cloud models for voice
                    <span className="block text-xs text-gray-500 dark:text-gray-400">The text of what you say then goes to the voice agent&apos;s provider.</span>
                </span>
            </label>
            {error && <p className="text-sm text-red-500">{error}</p>}
            <p className="text-xs text-gray-500 dark:text-gray-400">
                The model belongs to the agent. <Link href="/agents" className="underline">Change it under Agents.</Link> New conversations use your choice; open ones keep their agent.
            </p>
        </div>
    );
}
