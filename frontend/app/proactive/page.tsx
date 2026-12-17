"use client";

import { useCallback, useEffect, useState } from "react";
import { Lightbulb } from "lucide-react";
import { proactiveApi, type ProactiveReport, type Suggestion, type SuggestionAnswer, type WeeklyCounts } from "@/lib/api";

const ANSWERS: [SuggestionAnswer, string][] = [
    ["useful_now", "Useful then"],
    ["useful_later", "Useful, but it could wait"],
    ["known", "I knew already"],
    ["not_useful", "Not useful"],
    ["never", "Never this"],
];
const HELD: Record<string, string> = {
    low: "score too low", quiet: "quiet hours", budget: "three were told that day", apart: "less than an hour after another", repeated: "told within a day before",
};
const message = (e: unknown) => (e instanceof Error ? e.message : String(e));
const percent = (n: number | null) => (n === null ? "–" : `${Math.round(n * 100)}%`);
const FORMULAS = [["product", "Multiplied"], ["weighted", "Weighted mean"]] as const;

function Why({ s }: { s: Suggestion }) {
    if (!s.why) return null;
    return (
        <p className="text-stone-500">
            {Object.entries(s.why.parts).map(([name, value]) => `${name} ${value.toFixed(2)}`).join(", ")}.{" "}
            {FORMULAS.map(([key, name]) => {
                const f = s.why![key];
                return `${name}: ${f.score.toFixed(2)}, ${f.at ? `told you at ${new Date(f.at).toLocaleString()}` : `quiet (${HELD[f.held ?? ""] ?? "it was over first"})`}. `;
            })}
        </p>
    );
}

function Report({ r }: { r: ProactiveReport }) {
    const lines: [string, (f: ProactiveReport["formulas"]["product"]) => string | number][] = [
        ["Times it would have interrupted you", f => f.interruptions],
        ["Of these you rated", f => f.rated],
        ["Useful", f => percent(f.usefulness)],
        ["Useful at that moment", f => percent(f.effectiveness)],
        ["Not useful", f => f.dismissed],
        ["Known already", f => f.duplicates],
        ["Useful, but it kept quiet", f => f.missed],
        ["Ranks useful above useless", f => percent(f.separation)],
    ];
    return (
        <section className="space-y-2">
            <h2 className="font-semibold text-stone-900">What the ratings show</h2>
            <p className="text-stone-500">
                Day {r.days} of {r.goal.days}. Suggestions can be turned on once {Math.round(r.goal.usefulness * 100)}% of at least {r.goal.rated} rated ones were useful.
                {" "}{r.unrated} to rate, {r.reported_missed} missed ones reported.
            </p>
            <div className="overflow-x-auto bg-white border border-stone-200 rounded-xl">
                <table className="w-full text-left">
                    <thead><tr className="border-b border-stone-200"><th scope="col" className="px-4 py-2 font-medium">Scoring</th>
                        {FORMULAS.map(([key, name]) => <th key={key} scope="col" className="px-4 py-2 font-medium">{name}</th>)}</tr></thead>
                    <tbody>
                        {lines.map(([label, value]) => (
                            <tr key={label} className="border-b border-stone-100 last:border-0">
                                <th scope="row" className="px-4 py-2 font-normal text-stone-600">{label}</th>
                                {FORMULAS.map(([key]) => <td key={key} className="px-4 py-2 tabular-nums">{value(r.formulas[key])}</td>)}
                            </tr>
                        ))}
                        <tr><th scope="row" className="px-4 py-2 font-medium">Goal reached</th>
                            {FORMULAS.map(([key]) => <td key={key} className="px-4 py-2">{r.goal_met[key] ? "Yes" : "Not yet"}</td>)}</tr>
                    </tbody>
                </table>
            </div>
        </section>
    );
}

const SOURCES: Record<string, string> = { sutra: "Sutra", git: "Git" };
const PATTERNS: Record<string, string> = {
    automation_failed: "Automation runs that failed", gate_refused: "Workflow approvals declined or run out",
    action_refused: "Action approvals declined or run out", tests_broken: "Reviews with failing tests", started_again: "Tasks begun more than once",
};
const local = (day: string) => new Date(`${day}T12:00`).toLocaleDateString();

function Sources({ r }: { r: ProactiveReport }) {
    const says = (s: ProactiveReport["sources"][number]) => ({
        ok: "working", never: "has never reported", failing: `can't be read (${s.error})`,
        silent: `silent since ${s.ok_at && new Date(s.ok_at).toLocaleString()}`,
    })[s.state];
    return (
        <section className="space-y-2">
            <h2 className="font-semibold text-stone-900">Where it looks</h2>
            <ul className="bg-white border border-stone-200 rounded-xl divide-y divide-stone-100">
                {r.sources.map(s => (
                    <li key={s.source} className="px-4 py-2 flex flex-wrap justify-between gap-2">
                        <span>{SOURCES[s.source] ?? s.source}: <span className={s.state === "ok" ? "" : "text-red-700"}>{says(s)}</span></span>
                        <span className="text-stone-500">{s.active_signals} signals now, {s.reports} reports so far</span>
                    </li>
                ))}
            </ul>
        </section>
    );
}

function Activity({ r }: { r: ProactiveReport }) {
    const days = r.activity.filter(d => d.looks || d.new || d.rated);
    if (!days.length) return null;
    return (
        <section className="space-y-2">
            <h2 className="font-semibold text-stone-900">Day by day</h2>
            <div className="overflow-x-auto bg-white border border-stone-200 rounded-xl">
                <table className="w-full text-left">
                    <thead><tr className="border-b border-stone-200">{["Day", "Hours watched", "New", "Would tell (multiplied)", "Would tell (weighted)", "Rated"].map(h =>
                        <th key={h} scope="col" className="px-4 py-2 font-medium">{h}</th>)}</tr></thead>
                    <tbody>{days.map(d => (
                        <tr key={d.day} className="border-b border-stone-100 last:border-0 tabular-nums">
                            <th scope="row" className="px-4 py-2 font-normal text-stone-600">{local(d.day)}</th>
                            {[(d.looks / 60).toFixed(1), d.new, d.product, d.weighted, d.rated].map((v, i) => <td key={i} className="px-4 py-2">{v}</td>)}
                        </tr>))}</tbody>
                </table>
            </div>
        </section>
    );
}

function Counts({ c, onDelete }: { c: WeeklyCounts; onDelete: () => void }) {
    const [sure, setSure] = useState(false);
    if (!c.sources.length && !Object.keys(c.patterns).length) return null;
    return (
        <section className="space-y-2">
            <h2 className="font-semibold text-stone-900">Counted for finding patterns later</h2>
            <p className="text-stone-500">
                Only how often something happened, out of how often it could have. No names or titles. Deleted after {c.kept_days} days.
                {" "}{c.excluded_workspaces} confidential workspaces are left out.
            </p>
            <ul className="bg-white border border-stone-200 rounded-xl divide-y divide-stone-100">
                {Object.entries(c.patterns).map(([pattern, weeks]) => (
                    <li key={pattern} className="px-4 py-2">
                        {PATTERNS[pattern] ?? pattern}
                        {weeks.slice(-4).reverse().map(w => (
                            <span key={w.week} className="block text-stone-500 tabular-nums">
                                Week of {local(w.week)}: {w.occurrences} of {w.opportunities} ({percent(w.rate)})
                            </span>))}
                    </li>
                ))}
                {!Object.keys(c.patterns).length && <li className="px-4 py-2 text-stone-500">Nothing counted yet.</li>}
            </ul>
            <button type="button" onClick={() => (sure ? (setSure(false), onDelete()) : setSure(true))} onBlur={() => setSure(false)}
                className="px-3 py-1.5 rounded-lg border border-stone-300 hover:bg-stone-50">
                {sure ? "Delete all counts now?" : "Delete these counts"}
            </button>
        </section>
    );
}

export default function ProactivePage() {
    const [items, setItems] = useState<Suggestion[] | null>(null);
    const [report, setReport] = useState<ProactiveReport | null>(null);
    const [counts, setCounts] = useState<WeeklyCounts | null>(null);
    const [note, setNote] = useState("");
    const [said, setSaid] = useState("");
    const [problem, setProblem] = useState("");

    const load = useCallback(async () => {
        try {
            const [suggestions, figures, weekly] = await Promise.all([proactiveApi.suggestions(), proactiveApi.report(), proactiveApi.counts()]);
            setItems(suggestions);
            setReport(figures);
            setCounts(weekly);
            setProblem("");
        } catch (e) { setProblem(message(e)); }
    }, []);
    useEffect(() => {
        load();
        const timer = setInterval(load, 60_000);
        return () => clearInterval(timer);
    }, [load]);

    async function rate(s: Suggestion, answer: SuggestionAnswer) {
        try {
            const rated = await proactiveApi.answer(s.id, s.answer === answer ? null : answer);
            setItems(old => old?.map(i => (i.id === s.id ? rated : i)) ?? null); // stays in place, so nothing jumps
            setReport(await proactiveApi.report());
        } catch (e) { setProblem(message(e)); }
    }

    async function deleteCounts() {
        try {
            await proactiveApi.deleteCounts();
            setCounts(await proactiveApi.counts());
        } catch (e) { setProblem(message(e)); }
    }

    async function tell(e: React.FormEvent) {
        e.preventDefault();
        try {
            await proactiveApi.missed(note.trim());
            setNote("");
            setSaid("Thanks, noted.");
            await load();
        } catch (error) { setProblem(message(error)); }
    }

    return (
        <div className="flex flex-col h-full">
            <div className="px-6 py-4 border-b border-stone-200 bg-white">
                <h1 className="text-xl font-semibold text-stone-900 flex items-center gap-2">
                    <Lightbulb className="w-5 h-5 text-red-500" /> Suggestions
                </h1>
                <p className="text-sm text-stone-500">A trial. Sutra notes what it would have told you and when, and tells you nothing. Your ratings decide whether it may.</p>
            </div>
            <div className="flex-1 overflow-auto p-6">
                <div className="max-w-5xl space-y-6 text-sm">
                    {problem && <p role="alert" className="text-red-700">{problem}</p>}
                    {!items && !problem && <p role="status" className="text-stone-500">Loading…</p>}
                    {items && (
                        <section className="space-y-2">
                            <h2 className="font-semibold text-stone-900">Would you have wanted to hear this?</h2>
                            {!items.length && <p className="text-stone-500">Nothing so far.</p>}
                            {items.map(s => (
                                <div key={s.id} className="bg-white border border-stone-200 rounded-xl px-4 py-3 space-y-3">
                                    <div>
                                        <p className="text-stone-900 break-words">{s.text}</p>
                                        <p className="text-stone-500">{new Date(s.at).toLocaleString()}{s.over && ", no longer the case"}</p>
                                    </div>
                                    <div role="group" aria-label={`Rate: ${s.text}`} className="flex flex-wrap gap-2">
                                        {ANSWERS.map(([answer, label]) => (
                                            <button key={answer} type="button" aria-pressed={s.answer === answer} onClick={() => rate(s, answer)}
                                                className={`px-3 py-1.5 rounded-lg border ${s.answer === answer ? "bg-stone-900 text-white border-stone-900" : "border-stone-300 hover:bg-stone-50"}`}>
                                                {label}
                                            </button>
                                        ))}
                                    </div>
                                    <Why s={s} />
                                </div>
                            ))}
                        </section>
                    )}
                    {items && (
                        <form onSubmit={tell} className="space-y-2">
                            <label htmlFor="missed" className="font-semibold text-stone-900 block">Something Sutra should have told you?</label>
                            <div className="flex flex-wrap gap-2">
                                <input id="missed" value={note} maxLength={1000} onChange={e => { setNote(e.target.value); setSaid(""); }}
                                    className="flex-1 min-w-60 px-3 py-1.5 rounded-lg border border-stone-300 bg-white" />
                                <button type="submit" disabled={!note.trim()} className="px-3 py-1.5 rounded-lg bg-stone-900 text-white disabled:opacity-50">Note it</button>
                            </div>
                            <p role="status" className="text-stone-500">{said}</p>
                        </form>
                    )}
                    {report && <><Sources r={report} /><Report r={report} /><Activity r={report} /></>}
                    {counts && <Counts c={counts} onDelete={deleteCounts} />}
                </div>
            </div>
        </div>
    );
}
