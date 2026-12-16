"use client";

import { useCallback, useEffect, useState } from "react";
import { automationsApi, type AutomationRun } from "@/lib/api";

const KINDS: Record<AutomationRun["kind"], string> = { job: "Job", workflow: "Workflow", trigger: "Trigger", checkin: "Check-in", review: "Review" };
const ENDED: AutomationRun["status"][] = ["succeeded", "failed", "cancelled", "outcome_unknown"];

function state(a: AutomationRun): [string, string] {
    if (a.unknown.length) return ["Needs an answer", "bg-amber-50 text-amber-700 border-amber-200"];
    if (a.kind === "review" && a.status === "waiting_gate") return ["Running the tests", "bg-stone-50 text-stone-600 border-stone-200"];
    if (a.approvals || a.status === "waiting_gate") return ["Waiting for your approval", "bg-amber-50 text-amber-700 border-amber-200"];
    switch (a.status) {
        case "succeeded": return ["Done", "bg-green-50 text-green-700 border-green-200"];
        case "failed": return ["Failed", "bg-red-50 text-red-700 border-red-200"];
        case "outcome_unknown": return ["Unknown outcome", "bg-amber-50 text-amber-700 border-amber-200"];
        case "cancelled": return ["Stopped", "bg-stone-50 text-stone-600 border-stone-200"];
        default: return ["Under way", "bg-stone-50 text-stone-600 border-stone-200"];
    }
}

const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

/** Jobs, workflows, triggers and check-ins that are under way or have ended. */
export function Automations() {
    const [items, setItems] = useState<AutomationRun[] | null>(null);
    const [problem, setProblem] = useState("");

    const load = useCallback(async () => {
        try { setItems(await automationsApi.list()); } catch (e) { setProblem(message(e)); }
    }, []);
    useEffect(() => {
        load();
        const timer = setInterval(load, 5000);
        return () => clearInterval(timer);
    }, [load]);

    async function change(work: Promise<unknown>) {
        setProblem("");
        try { await work; } catch (e) { setProblem(message(e)); }
        await load();
    }

    if (!items) return <p role={problem ? "alert" : "status"} className="text-sm text-stone-500">{problem || "Loading…"}</p>;
    return (
        <div className="max-w-5xl space-y-3 text-sm text-stone-700">
            {problem && <p role="alert" className="text-red-700">{problem}</p>}
            {!items.length && <p className="text-stone-500">No automation has run yet. Those from before approvals were added aren&apos;t listed.</p>}
            {items.map(a => {
                const [label, color] = state(a);
                return (
                    <div key={a.id} className="bg-white border border-stone-200 rounded-xl px-4 py-3 space-y-3">
                        <div className="flex flex-wrap items-center gap-3">
                            <div className="flex-1 min-w-60">
                                <p className="font-medium text-stone-900 break-words">{a.name}</p>
                                <p className="text-stone-500">
                                    {KINDS[a.kind]}, started {new Date(a.created_at).toLocaleString()}{a.private && ", private"}
                                </p>
                                {a.error && <p className="text-stone-700 break-words">{a.error}</p>}
                            </div>
                            <span className={`text-xs font-medium px-2.5 py-1 rounded-full border ${color}`}>{label}</span>
                            {!ENDED.includes(a.status) && (
                                <button className="text-red-700 hover:underline" onClick={() => change(automationsApi.cancel(a.id))}>Stop</button>
                            )}
                        </div>
                        {a.unknown.map(u => (
                            <div key={u.id} className="border-t border-stone-100 pt-3 space-y-2">
                                <p>
                                    <strong>{u.tool}</strong> was interrupted. Did it take effect? Please check before you answer:
                                    the automation goes on with what you say.
                                </p>
                                {u.arguments && (
                                    <pre className="text-xs bg-stone-50 rounded-lg p-3 whitespace-pre-wrap break-words max-h-48 overflow-auto">{JSON.stringify(u.arguments, null, 2)}</pre>
                                )}
                                <div className="flex gap-3">
                                    <button className="px-3 py-1.5 rounded-lg border border-stone-200" onClick={() => change(automationsApi.settle(a.id, u.id, "applied"))}>Yes, it did</button>
                                    <button className="px-3 py-1.5 rounded-lg border border-stone-200" onClick={() => change(automationsApi.settle(a.id, u.id, "not_applied"))}>No, it didn&apos;t</button>
                                </div>
                            </div>
                        ))}
                    </div>
                );
            })}
        </div>
    );
}
