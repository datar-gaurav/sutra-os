"use client";

import { useCallback, useEffect, useState } from "react";
import { Lightbulb } from "lucide-react";
import { proactiveApi, type ProactiveReport, type Suggestion, type SuggestionAnswer } from "@/lib/api";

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

export default function ProactivePage() {
    const [items, setItems] = useState<Suggestion[] | null>(null);
    const [report, setReport] = useState<ProactiveReport | null>(null);
    const [note, setNote] = useState("");
    const [said, setSaid] = useState("");
    const [problem, setProblem] = useState("");

    const load = useCallback(async () => {
        try {
            const [suggestions, figures] = await Promise.all([proactiveApi.suggestions(), proactiveApi.report()]);
            setItems(suggestions);
            setReport(figures);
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
                    {report && <Report r={report} />}
                </div>
            </div>
        </div>
    );
}
