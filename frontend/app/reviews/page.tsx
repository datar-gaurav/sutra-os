"use client";

import { useCallback, useEffect, useState } from "react";
import { FlaskConical } from "lucide-react";
import { reviewsApi, type Review, type ReviewRepository } from "@/lib/api";

const GREY = "bg-stone-50 text-stone-600 border-stone-200";

function state(r: Review): [string, string] {
    if (r.state === "cancelled") return ["Stopped", GREY];
    if (r.state === "failed") return ["No report", "bg-amber-50 text-amber-700 border-amber-200"];
    if (r.state === "waiting") return ["Waiting for the worker", GREY];
    if (r.state === "testing") return ["Running the tests", GREY];
    if (r.state === "tested") return ["Writing the report", GREY];
    if (r.result === "passed") return ["Tests passed", "bg-green-50 text-green-700 border-green-200"];
    if (r.result === "failed") return ["Tests failed", "bg-red-50 text-red-700 border-red-200"];
    if (r.result === "flaky") return ["Flaky", "bg-amber-50 text-amber-700 border-amber-200"];
    if (r.result === "inconclusive") return ["Inconclusive", "bg-amber-50 text-amber-700 border-amber-200"];
    return ["Could not run", "bg-amber-50 text-amber-700 border-amber-200"];
}

const message = (e: unknown) => (e instanceof Error ? e.message : String(e));
const underWay = (r: Review) => ["waiting", "testing", "tested"].includes(r.state);

/** The report is plain text with **bold**, lists and one quote. Nothing in it becomes a link or HTML. */
function Report({ text }: { text: string }) {
    return (
        <div className="space-y-2 text-stone-700">
            {text.split("\n\n").map((part, i) => (
                <p key={i} className={`whitespace-pre-wrap break-words ${part.startsWith("> ") ? "border-l-2 border-stone-300 pl-3 text-stone-600" : ""}`}>
                    {part.replace(/^> /, "").split("**").map((piece, n) => (n % 2 ? <strong key={n}>{piece}</strong> : piece))}
                </p>
            ))}
        </div>
    );
}

function Evidence({ id }: { id: string }) {
    const [seen, setSeen] = useState<Review | null>(null);
    const [problem, setProblem] = useState("");
    useEffect(() => { reviewsApi.get(id).then(setSeen).catch(e => setProblem(message(e))); }, [id]);
    if (!seen) return <p role={problem ? "alert" : "status"} className="text-stone-500">{problem || "Loading…"}</p>;
    const e = seen.evidence;
    if (!e?.command) return <p className="text-stone-500">There is none, or it was deleted after a week.</p>;
    return (
        <div className="space-y-2">
            <p className="text-stone-500 break-words">
                <code>{e.command.join(" ")}</code>, exit code {e.exit_code ?? "none"}
                {Object.entries(e.tools ?? {}).map(([name, version]) => `, ${name} ${version}`)}
            </p>
            <pre tabIndex={0} aria-label="End of the output" className="max-h-80 overflow-auto rounded-lg bg-stone-50 border border-stone-200 p-3 text-xs whitespace-pre-wrap break-words">{e.output || "No output."}</pre>
        </div>
    );
}

export default function ReviewsPage() {
    const [items, setItems] = useState<Review[] | null>(null);
    const [repos, setRepos] = useState<ReviewRepository[]>([]);
    const [open, setOpen] = useState<string | null>(null);
    const [problem, setProblem] = useState("");
    const [loadProblem, setLoadProblem] = useState("");

    const load = useCallback(async () => {
        try {
            const [reviews, repositories] = await Promise.all([reviewsApi.list(), reviewsApi.repositories()]);
            setItems(reviews);
            setRepos(repositories);
            setLoadProblem("");
        } catch (e) { setLoadProblem(message(e)); }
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

    return (
        <div className="flex flex-col h-full">
            <div className="px-6 py-4 border-b border-stone-200 bg-white">
                <h1 className="text-xl font-semibold text-stone-900 flex items-center gap-2">
                    <FlaskConical className="w-5 h-5 text-red-500" /> Reviews
                </h1>
                <p className="text-sm text-stone-500">Runs the tests of one commit in a sealed copy on your Mac. Your checkout isn&apos;t touched.</p>
            </div>
            <div className="flex-1 overflow-auto p-6">
                <div className="max-w-5xl space-y-6 text-sm">
                    {(problem || loadProblem) && <p role="alert" className="text-red-700">{problem || loadProblem}</p>}
                    {items && (
                        <section className="space-y-2">
                            <h2 className="font-semibold text-stone-900">Repositories</h2>
                            {!repos.length && <p className="text-stone-500">The review worker isn&apos;t running. How to start it is in scripts/review_worker/README.md.</p>}
                            {repos.map(r => (
                                <div key={r.name} className="bg-white border border-stone-200 rounded-xl px-4 py-3 flex flex-wrap items-center gap-3">
                                    <div className="flex-1 min-w-60">
                                        <p className="font-medium text-stone-900">{r.name}</p>
                                        <p className="text-stone-500 break-words">
                                            {r.sha ? <>{r.branch} at <code>{r.sha.slice(0, 8)}</code>: {r.subject}</> : "This repository can't be read."}
                                        </p>
                                    </div>
                                    <button type="button" disabled={!r.sha || items.some(i => i.repo === r.name && i.sha === r.sha && underWay(i))}
                                        onClick={() => change(reviewsApi.start(r.name, r.sha))}
                                        className="px-3 py-1.5 rounded-lg bg-stone-900 text-white disabled:opacity-50">
                                        Review this commit
                                    </button>
                                </div>
                            ))}
                        </section>
                    )}
                    {!items && !loadProblem && <p role="status" className="text-stone-500">Loading…</p>}
                    {items && (
                        <section className="space-y-2">
                            <h2 className="font-semibold text-stone-900">Reports</h2>
                            {!items.length && <p className="text-stone-500">There are no reviews yet.</p>}
                            {items.map(r => {
                                const [label, color] = state(r);
                                return (
                                    <div key={r.id} className="bg-white border border-stone-200 rounded-xl px-4 py-3 space-y-3">
                                        <div className="flex flex-wrap items-center gap-3">
                                            <p className="flex-1 min-w-60 text-stone-500">
                                                <span className="font-medium text-stone-900">{r.repo}</span> <code>{r.sha.slice(0, 8)}</code>, {new Date(r.created_at).toLocaleString()}
                                            </p>
                                            <span className={`text-xs font-medium px-2.5 py-1 rounded-full border ${color}`}>{label}</span>
                                            {underWay(r) && (
                                                <button type="button" onClick={() => change(reviewsApi.cancel(r.id))} className="px-3 py-1 rounded-lg border border-stone-300">Stop</button>
                                            )}
                                        </div>
                                        {r.report ? <Report text={r.report} /> : r.error && <p className="text-stone-700 break-words">{r.error}</p>}
                                        {r.state === "done" && (
                                            <button type="button" aria-expanded={open === r.id} onClick={() => setOpen(open === r.id ? null : r.id)} className="underline text-stone-600">
                                                {open === r.id ? "Hide evidence" : "Show evidence"}
                                            </button>
                                        )}
                                        {open === r.id && <Evidence id={r.id} />}
                                    </div>
                                );
                            })}
                        </section>
                    )}
                </div>
            </div>
        </div>
    );
}
