"use client";

import { useCallback, useEffect, useState } from "react";
import { authorizationApi, type AuthorizationSummary, type Outcome, type Service } from "@/lib/api";

const OUTCOMES: [Outcome, string, string][] = [
    ["allowed", "Allowed", "Ran. It only reads, is a note, or you had approved it"],
    ["audited", "Not checked yet", "Ran, but will need approval once approvals are enforced"],
    ["asked", "Asked", "You were asked"],
    ["approved", "Approved", "You approved it"],
    ["rejected", "Rejected", "You rejected it"],
    ["expired", "Expired", "Nobody answered in time"],
    ["refused", "Refused", "Not run, without asking you"],
    ["unknown", "Unknown", "Started, and it isn't certain whether it took effect"],
];

const MODES: Record<string, string> = {
    off: "Approvals are off for older automations. New ones always need them.",
    audit: "Older automations run without approval and are counted here. New ones need it.",
    enforce: "Everything that changes something needs approval.",
};

const STATES: Record<Service["state"], [string, string]> = {
    permitted: ["Permitted", "bg-green-50 text-green-700 border-green-200"],
    waiting: ["Waiting for you", "bg-amber-50 text-amber-700 border-amber-200"],
    audited: ["From before, not checked yet", "bg-stone-50 text-stone-600 border-stone-200"],
};

const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

/** What was allowed and what wasn't, and which services may act on their own. */
export function Authorization() {
    const [days, setDays] = useState(7);
    const [summary, setSummary] = useState<AuthorizationSummary | null>(null);
    const [services, setServices] = useState<Service[]>([]);
    const [problem, setProblem] = useState("");

    const load = useCallback(async () => {
        try {
            const [a, b] = await Promise.all([authorizationApi.summary(days), authorizationApi.services()]);
            setSummary(a);
            setServices(b);
        } catch (e) { setProblem(message(e)); }
    }, [days]);
    useEffect(() => { load(); }, [load]);

    async function change(work: Promise<unknown>) {
        setProblem("");
        try { await work; } catch (e) { setProblem(message(e)); }
        await load();
    }

    if (!summary) return <p role={problem ? "alert" : "status"} className="text-sm text-stone-500">{problem || "Loading…"}</p>;
    const now = summary.now;
    return (
        <div className="max-w-5xl space-y-10 text-sm text-stone-700">
            {problem && <p role="alert" className="text-red-700">{problem}</p>}
            <section className="space-y-3">
                <p>{MODES[summary.mode] ?? summary.mode}</p>
                <p>
                    Right now: {now.actions_pending + now.requests_pending} waiting for you,{" "}
                    {now.services_waiting} services not permitted, {now.outcomes_unknown} actions with an unknown outcome.
                </p>
            </section>

            <section className="space-y-3">
                <h2 className="font-semibold">Services that act on their own</h2>
                <p className="text-stone-500">
                    You permit one exactly as it is. If its address, script or recipient changes, it waits for you again.
                </p>
                {!services.length && <p className="text-stone-500">None.</p>}
                {services.map(s => (
                    <div key={s.subject} className="bg-white border border-stone-200 rounded-xl px-4 py-3 flex flex-wrap items-center gap-3">
                        <div className="flex-1 min-w-60">
                            <p className="font-medium text-stone-900">{s.name}{!s.active && " (paused)"}</p>
                            <p className="text-stone-500 break-words">{s.does}</p>
                        </div>
                        <span className={`text-xs font-medium px-2.5 py-1 rounded-full border ${STATES[s.state][1]}`}>{STATES[s.state][0]}</span>
                        {s.state !== "permitted" && (
                            <button className="px-3 py-1.5 rounded-lg bg-green-600 text-white" onClick={() => change(authorizationApi.permit(s))}>Permit</button>
                        )}
                        {s.state !== "waiting" && (
                            <button className="text-red-700 hover:underline" onClick={() => change(authorizationApi.revoke(s))}>Stop</button>
                        )}
                    </div>
                ))}
            </section>

            <section className="space-y-3">
                <div className="flex items-center justify-between">
                    <h2 className="font-semibold">Actions by tool</h2>
                    <select aria-label="Period" value={days} onChange={e => setDays(Number(e.target.value))}
                        className="border border-stone-200 rounded-lg px-3 py-1.5">
                        <option value={1}>Today</option>
                        <option value={7}>7 days</option>
                        <option value={30}>30 days</option>
                    </select>
                </div>
                <p className="text-stone-500">Only counts are kept, never what a tool was asked to do.</p>
                <div className="overflow-x-auto bg-white border border-stone-200 rounded-xl">
                    <table className="w-full tabular-nums">
                        <thead>
                            <tr className="text-xs text-stone-500 border-b border-stone-200">
                                <th className="text-left font-medium px-4 py-2">Tool</th>
                                <th className="text-left font-medium px-3 py-2">Class</th>
                                {OUTCOMES.map(([key, label, help]) => (
                                    <th key={key} title={help} className="text-right font-medium px-3 py-2 whitespace-nowrap">{label}</th>
                                ))}
                            </tr>
                        </thead>
                        <tbody>
                            <tr className="border-b border-stone-200 font-semibold text-stone-900">
                                <td className="px-4 py-2" colSpan={2}>All</td>
                                {OUTCOMES.map(([key]) => <td key={key} className="text-right px-3 py-2">{summary.totals[key] || "–"}</td>)}
                            </tr>
                            {summary.tools.map(t => (
                                <tr key={t.tool + t.kind} className="border-b border-stone-100 last:border-0">
                                    <td className="px-4 py-2 break-all">{t.tool}</td>
                                    <td className="px-3 py-2">{t.kind}</td>
                                    {OUTCOMES.map(([key]) => <td key={key} className="text-right px-3 py-2">{t[key] || "–"}</td>)}
                                </tr>
                            ))}
                        </tbody>
                    </table>
                </div>
            </section>
        </div>
    );
}
