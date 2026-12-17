"use client";

import { useCallback, useEffect, useState } from "react";
import {
    actionApprovalsApi, apiKeysApi, type ActionApproval, type ApiKey, type ApprovalDevice,
} from "@/lib/api";

const EFFECTS: Record<string, string> = {
    note: "Changes your notes",
    local: "Changes something on this Mac",
    desktop: "Opens or shows something on this Mac",
    external: "Reaches another service or person",
    destructive: "Can delete or overwrite something",
    security: "Touches credentials, permissions or automations",
    unknown: "Sutra doesn't know what this tool does",
};

const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

/** Actions that a run stopped for. Everything shown comes from the call itself, not from the agent's description. */
export function ActionQueue({ agentMap }: { agentMap: Record<string, string> }) {
    const [actions, setActions] = useState<ActionApproval[]>([]);
    const [busy, setBusy] = useState<string | null>(null);
    const [problem, setProblem] = useState("");

    const load = useCallback(async () => {
        try { setActions(await actionApprovalsApi.list()); } catch (e) { setProblem(message(e)); }
    }, []);
    useEffect(() => {
        load();
        const id = setInterval(load, 3000);
        return () => clearInterval(id);
    }, [load]);

    async function decide(shown: ActionApproval, approve: boolean) {
        setBusy(shown.id);
        setProblem("");
        try { await actionApprovalsApi.decide(shown, approve); } catch (e) { setProblem(message(e)); }
        await load();
        setBusy(null);
    }

    if (!actions.length && !problem) return null;
    return (
        <section className="space-y-3 max-w-3xl mb-8">
            <h2 className="text-sm font-semibold text-stone-700">Actions waiting for you</h2>
            {problem && <p role="alert" className="text-sm text-red-700">{problem}</p>}
            {actions.map(a => (
                <div key={a.id} className="bg-white rounded-xl border border-amber-200 shadow-sm px-5 py-4 space-y-3">
                    <div className="flex justify-between gap-4">
                        <h3 className="font-semibold text-stone-900">
                            {agentMap[a.agent_id] ?? "An agent"} wants to use <code>{a.tool}</code>
                        </h3>
                        <span className="text-xs text-stone-500 whitespace-nowrap">
                            until {new Date(a.expires_at).toLocaleTimeString()}
                        </span>
                    </div>
                    <p className="text-sm text-amber-700">{EFFECTS[a.kind] ?? EFFECTS.unknown}</p>
                    {a.target && <p className="text-sm text-stone-700 break-words">{a.target}</p>}
                    <pre className="text-xs bg-stone-900 text-stone-200 rounded-lg p-3 overflow-auto max-h-72 whitespace-pre-wrap break-words">
                        {JSON.stringify(a.arguments, null, 2)}
                    </pre>
                    {a.arguments_hidden && <p className="text-xs text-stone-500">Passwords or keys in these details are hidden.</p>}
                    {a.already_used.length > 0 && (
                        <p className="text-xs text-stone-500">Used before in this task: {a.already_used.join(", ")}</p>
                    )}
                    <div className="flex gap-2 items-center">
                        {a.touch_id
                            ? <p className="flex-1 text-sm text-stone-600">Approve this in Powerdial on your Mac with Touch ID.</p>
                            : (
                                <button disabled={busy === a.id} onClick={() => decide(a, true)}
                                    className="flex-1 py-2 text-sm font-medium rounded-lg bg-green-600 text-white hover:bg-green-700 disabled:opacity-50">
                                    Approve once
                                </button>
                            )}
                        <button disabled={busy === a.id} onClick={() => decide(a, false)}
                            className="flex-1 py-2 text-sm font-medium rounded-lg bg-red-100 text-red-700 hover:bg-red-200 disabled:opacity-50">
                            Reject
                        </button>
                    </div>
                </div>
            ))}
        </section>
    );
}

/** Where approvals may come from besides this page: Macs with Touch ID and apps that use an API key. */
export function ApprovalScreens() {
    const [devices, setDevices] = useState<ApprovalDevice[]>([]);
    const [keys, setKeys] = useState<ApiKey[]>([]);
    const [codes, setCodes] = useState<Record<string, string>>({});
    const [problem, setProblem] = useState("");
    const [desktop, setDesktop] = useState("");
    useEffect(() => { actionApprovalsApi.desktopKey().then(k => setDesktop(k.code)).catch(() => setDesktop("")); }, []);

    const load = useCallback(async () => {
        try {
            const [d, k] = await Promise.all([actionApprovalsApi.devices(), apiKeysApi.list()]);
            setDevices(d.filter(x => x.status !== "revoked"));
            setKeys(k.filter(x => x.is_active));
        } catch (e) { setProblem(message(e)); }
    }, []);
    useEffect(() => { load(); }, [load]);

    async function change(work: Promise<unknown>) {
        setProblem("");
        try { await work; } catch (e) { setProblem(message(e)); }
        await load();
    }

    return (
        <section className="max-w-3xl mt-10 space-y-4 text-sm text-stone-700">
            <h2 className="font-semibold">Where you can approve</h2>
            {problem && <p role="alert" className="text-red-700">{problem}</p>}
            <div className="space-y-2">
                <h3 className="text-xs font-semibold text-stone-500 uppercase tracking-wide">Macs with Touch ID</h3>
                {!devices.length && <p className="text-stone-500">None yet. The first approval in Powerdial on your Mac adds it here.</p>}
                {devices.map(d => (
                    <div key={d.id} className="flex items-center gap-3">
                        <span className="flex-1">{d.name}</span>
                        {d.status === "pending" && (
                            <form className="flex gap-2" onSubmit={e => {
                                e.preventDefault();
                                change(actionApprovalsApi.confirmDevice(d.id, codes[d.id] ?? ""));
                            }}>
                                <input aria-label={`Code shown on ${d.name}`} placeholder="Code on the Mac" maxLength={8} minLength={8} required
                                    className="border border-stone-200 rounded-lg px-3 py-1.5 w-40 uppercase"
                                    value={codes[d.id] ?? ""} onChange={e => setCodes({ ...codes, [d.id]: e.target.value })} />
                                <button className="px-3 py-1.5 rounded-lg bg-stone-800 text-white">Confirm</button>
                            </form>
                        )}
                        <button className="text-red-700 hover:underline" onClick={() => change(actionApprovalsApi.removeDevice(d.id))}>Remove</button>
                    </div>
                ))}
                {desktop && (
                    <p className="text-stone-500">
                        Sutra&apos;s code for opening things on the Mac: <span className="font-mono text-stone-800">{desktop}</span>.
                        Powerdial has to show the same one under Other apps.
                    </p>
                )}
            </div>
            <div className="space-y-2">
                <h3 className="text-xs font-semibold text-stone-500 uppercase tracking-wide">Apps with an API key</h3>
                <p className="text-stone-500">
                    Turn this on only for an app where you press the button yourself, such as Powerdial. It never replaces Touch ID.
                </p>
                {keys.map(k => (
                    <label key={k.id} className="flex items-center gap-3">
                        <input type="checkbox" checked={k.can_approve}
                            onChange={e => change(apiKeysApi.setCanApprove(k.id, e.target.checked))} />
                        {k.name} <span className="text-stone-400">{k.key_prefix}…</span>
                    </label>
                ))}
            </div>
        </section>
    );
}
