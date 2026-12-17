"""Command line: serve the API, ingest, run the agents, generate gold data and run evaluations."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

import typer

app = typer.Typer(no_args_is_help=True, add_completion=False, help="Ontology service")
gold_app = typer.Typer(no_args_is_help=True, help="Synthetic gold sets")
app.add_typer(gold_app, name="gold")
search_app = typer.Typer(no_args_is_help=True, help="Elasticsearch read models and hybrid search")
app.add_typer(search_app, name="search")
cdc_app = typer.Typer(no_args_is_help=True, help="Change data capture: Postgres to Elasticsearch through Debezium")
app.add_typer(cdc_app, name="cdc")


def _svc(db: Optional[str], backend: Optional[str]):
    from .config import Settings
    from .service import Service

    s = Settings.from_env()
    if db:
        s.database_url = db
    if backend:
        s.backend = backend
    return Service(settings=s)


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8000, db: Optional[str] = None, backend: Optional[str] = None) -> None:
    """Start the HTTP API and the review UI."""
    import uvicorn

    from .api import create_app

    uvicorn.run(create_app(_svc(db, backend)), host=host, port=port)


@app.command()
def demo(db: str = typer.Option("sqlite:///demo.db", help="Database to fill. Use a fresh one."),
         domain: str = typer.Option("saas_support", help="saas_support | insurance_claims | knowledge | temporal"), serve_after: bool = typer.Option(True, "--serve/--no-serve"),
         host: str = "127.0.0.1", port: int = 8000,
         backdate: bool = typer.Option(False, help="temporal only: learn each call the day after it took place, so questions about past belief have an answer")) -> None:
    """Load the synthetic sample corpus, run both agents on it, and open the workbench on the result."""
    from . import store as S
    from .evals import gold as G
    from .evals import harness as H

    svc = _svc(db, "heuristic")
    if svc.store.count(S.documents):
        typer.echo("this database already has documents; serving it as it is", err=True)
    elif domain == "knowledge":  # the planted scenario of docs/11: duplicates under two names, facts that are later denied or replaced
        from .evals import knowledge as K
        from .knowledge import after_population

        K.build(svc.store)
        typer.echo(json.dumps(after_population(svc.store, svc.backend)))
    elif domain == "temporal" and backdate:  # the same calls, each learned the day after it took place (docs/16)
        from .evals.replay import read_dated
        from .team import seed_demo

        r = read_dated(svc)
        seed_demo(svc)
        typer.echo(f"{r['calls']} dated calls, learned between {r['learned_from'][:10]} and {r['learned_to'][:10]}; {r['versions']} versions on record")
    elif domain == "temporal":  # the dated calls of docs/13, read one at a time so that our knowledge has a history too
        from .evals import temporal as TE
        from .team import seed_demo

        run_ = TE.Run(svc.backend, svc)
        docs = sorted(TE.build_world()["docs"], key=lambda d: (d["date"], d["ref"]))
        for i, d in enumerate(docs[5:] + docs[:5]):  # the five oldest calls turn up last
            run_.read(d)
        seed_demo(svc)
        from .timeline_api import seed_story

        seed_story(svc)  # two corrections by people, so the knowledge axis shows more than the agents
        typer.echo(f"{len(docs)} dated calls read one at a time; {svc.store.temporal.axes()['versions']} versions on record")
    else:
        g = H.Gold(G.generate(domain))
        located = H.ingest_gold(svc.store, g, g.data["documents"])
        for kind in ("discovery", "population"):
            run = svc.run(kind)
            typer.echo(f"{kind}: {run['status']} {run['error'] or ''}")
        m = svc.metrics()["counts"]
        typer.echo(f"{m['documents']} sources, {m['entities']} entities, {sum(m['assertions'].values())} facts")
        from .team import seed_demo

        seed_demo(svc)  # five people with work in flight, so the team screens have something in them
        from .active import seed_demo as seed_learning
        from .evals.active import oracle

        n = seed_learning(svc, oracle(svc.store, g, located))  # two of them have reviewed a little already
        typer.echo(f"{n} facts reviewed by the demo team, so the Learning screen has a history")
    from .alerts import seed_demo as seed_alerts

    # watches, and a few new calls that raise alerts (only on a fresh database with a team); ONTOSVC_DEMO_ALERTS=0 leaves them out
    seeded = seed_alerts(svc) if os.environ.get("ONTOSVC_DEMO_ALERTS", "1") != "0" else {}
    if seeded:
        typer.echo(f"alerts: {json.dumps(seeded)}")
    from .align.service import Aligner

    if Aligner(svc.store).state() is None:  # first suggestions of mappings to schema.org and FIBO, for the Standards screen
        a = Aligner(svc.store).refresh()
        typer.echo(f"alignment: {a['suggestions']} candidate mappings to {', '.join(a['vocabularies'])}")
    if serve_after:
        import uvicorn

        from .api import create_app

        typer.echo(f"workbench: http://{host}:{port}/")
        uvicorn.run(create_app(svc), host=host, port=port)


@app.command()
def alerts(db: Optional[str] = None, today: str = typer.Option("", help="Pretend it is this day when checking end dates.")) -> None:
    """Look for contradicted, expired and changed facts since the last scan and alert the people concerned."""
    from .alerts import Alerts

    typer.echo(json.dumps(Alerts(_svc(db, "heuristic")).scan(today or None)))


@app.command()
def ask(question: str, db: Optional[str] = None, valid_at: Optional[str] = typer.Option(None, help="the day in the world to answer for, when the question names none"),
        tx_at: Optional[str] = typer.Option(None, help="the moment of knowledge to answer from, when the question names none"),
        claude: bool = typer.Option(False, help="have Claude word the answer from the retrieved facts (costs money; the default costs nothing)"),
        as_json: bool = typer.Option(False, "--json")) -> None:
    """Answer a question from the graph, with the facts and source quotes it rests on."""
    import re

    from .ask import ask as ask_

    a = ask_(_svc(db, "claude" if claude else None), question, valid_at, tx_at, mode="claude" if claude else "rules")
    if as_json:
        typer.echo(json.dumps(a, indent=1, default=str))
        return
    i = a["interpretation"]
    typer.echo(f"world: {i['valid']['label']}   knowledge: {i['known']['label']}   written by: {a['writer']}\n")
    typer.echo(re.sub(r"\*\*", "", a["answer"]))
    if a["compare"]:
        typer.echo("\nToday: " + re.sub(r"\*\*", "", a["compare"]["text"]))
    for n in a["notes"]:
        typer.echo(f"\nNote: {n}")
    for c in a["citations"]:
        typer.echo(f"\n[{c['n']}] {c['text']}" + (f"  ({c.get('valid_from') or '?'} to {c.get('valid_to') or 'open'}, {str(c.get('review')).lower()})" if c["kind"] == "fact" else ""))
        for e in c["evidence"]:
            typer.echo(f"      “{e['quote']}”  ({e['doc_title']})")


@app.command()
def ingest(path: Path, db: Optional[str] = None) -> None:
    """Ingest a file or a directory: transcripts (.json, .vtt, .srt, .txt), pages (.html, .md, .json) and documents (.pdf, .docx, .pptx)."""
    from . import ingest as I

    svc = _svc(db, "heuristic")
    ids = svc.sync_directory(str(path)) if path.is_dir() else [I.ingest(svc.store, I.parse_file(path), svc.redactor)]
    typer.echo(f"ingested {len(ids)} document(s)")


@app.command()
def discover(db: Optional[str] = None, backend: Optional[str] = None) -> None:
    """Find schema changes in the ingested documents and apply them. Review corrects them afterwards
    (set ONTOSVC_REVIEW_MODE=gated to hold them for review instead)."""
    svc = _svc(db, backend)
    run = svc.run("discovery")
    typer.echo(json.dumps({k: run[k] for k in ("status", "stats", "error")}, indent=1))


@app.command()
def populate(db: Optional[str] = None, backend: Optional[str] = None, only_new: bool = False) -> None:
    """Extract facts against the accepted ontology."""
    run = _svc(db, backend).run("population", only_new=only_new)
    typer.echo(json.dumps({k: run[k] for k in ("status", "stats", "error")}, indent=1))


@app.command()
def export(fmt: str = typer.Argument("owl", help="owl | shacl | linkml | jsonschema | json | sssom | jsonld-context | instances | instances-jsonld"),
           db: Optional[str] = None, mappings: str = typer.Option("accepted", help="accepted | all | none: which mappings to standard vocabularies to write"),
           review: bool = typer.Option(True, "--review/--no-review", help="write the review status of every element")) -> None:
    """Print the accepted ontology in an interchange format. OWL carries review status and accepted mappings."""
    from .export import export as ex

    st = _svc(db, "heuristic").store
    typer.echo(ex(st.ontology(), fmt, st, mappings, review)[0])


align_app = typer.Typer(help="Align the learned ontology to standard vocabularies (schema.org, FIBO, your own).", no_args_is_help=True)
app.add_typer(align_app, name="align")


@align_app.command("run")
def align_run(db: Optional[str] = None, embedder: Optional[str] = typer.Option(None, help="none | auto | m2v:<model> | st:<model>")) -> None:
    """Match every class and property against the vocabularies and store the suggestions. Decisions people made stay."""
    from .align.service import Aligner

    typer.echo(json.dumps(Aligner(_svc(db, "heuristic").store).refresh(embedder=embedder), indent=1))


@align_app.command("show")
def align_show(db: Optional[str] = None) -> None:
    """Print the best suggestion or decision for every class and property."""
    from .align.service import Aligner

    v = Aligner(_svc(db, "heuristic").store).view()
    for e in v["elements"]:
        cells = []
        for vid, s in e["slots"].items():
            t = s["accepted"] or s["suggestion"]
            cells.append(f"{vid}: " + (f"{t['term']} ({t['relation']}, {'accepted' if s['accepted'] else format(t['confidence'], '.2f')})" if t else s["state"].replace("_", " ")))
        typer.echo(f"{e['kind']:8} {e['label']:26} " + " | ".join(cells))


@align_app.command("accept")
def align_accept(min_confidence: float = typer.Option(0.9, help="accept every undecided suggestion at or above this"), db: Optional[str] = None,
                 reviewer: str = "cli") -> None:
    """Accept confident suggestions in bulk."""
    from .align.service import Aligner

    typer.echo(json.dumps(Aligner(_svc(db, "heuristic").store).bulk_accept(min_confidence, by=reviewer)["accepted"]))


@align_app.command("vocabularies")
def align_vocabs() -> None:
    """List the vocabularies the matcher knows."""
    from .align import vocab as V

    for v in V.registry().values():
        typer.echo(json.dumps(v.meta()))


@align_app.command("add-vocab")
def align_add_vocab(path: Path, vid: str = typer.Option(..., "--id", help="short id, e.g. org"), name: str = typer.Option(..., help="display name"),
                    namespace: list[str] = typer.Option(..., help="keep terms whose IRI starts with this (repeatable)"),
                    prefix: Optional[str] = typer.Option(None, help="CURIE prefix when there is one namespace"),
                    homepage: str = "", license: str = "", fmt: Optional[str] = typer.Option(None, "--format", help="rdflib format; guessed from the file name")) -> None:
    """Add any OWL or RDFS vocabulary (Turtle, RDF/XML, JSON-LD) to the matcher. It is stored in the state directory."""
    from rdflib import Graph

    from .align import vocab as V

    g = Graph()
    g.parse(str(path), format=fmt)
    v = V.from_rdf(g, vid, name, namespace, license=license, homepage=homepage, prefix=prefix)
    if not v.terms:
        raise typer.BadParameter("no class or property of that namespace was found in the file")
    V.dump(v, V.user_dir() / f"{vid}.json.gz")
    typer.echo(json.dumps(v.meta()))


@app.command("eval-align")
def eval_align(strict: bool = False, embedder: Optional[str] = None, rows: bool = False, fit: bool = False) -> None:
    """Score the alignment matcher on the labelled set of the two demo domains."""
    from .evals import alignment as A

    r = A.run(embedder)
    if fit:
        typer.echo(f"calibration fitted on saas_support: {A.fit([x for x in r['rows'] if x['domain'] == 'saas_support'])}")
    if rows:
        for x in r["rows"]:
            if x["top"] or x["ok"]:
                typer.echo(f"{x['domain'][:5]} {x['kind'][:5]:5} {x['label']:24} {x['vocab']:6} {str(x['top']):44} {x['conf']:.2f} rank={x['rank']} {x['verdict']}")
    typer.echo(json.dumps({k: r[k] for k in ("embedder", "missing_terms", "domains", "all", "gates")}, indent=1))
    if strict and (r["missing_terms"] or not all(g["pass"] for g in r["gates"])):
        raise typer.Exit(1)


@app.command()
def validate(db: Optional[str] = None) -> None:
    """Run every tier 3 validity check. Exit code 1 when anything is violated."""
    from .validate import validate_all

    res = validate_all(_svc(db, "heuristic").store)
    typer.echo(json.dumps({"total": res["total"], "counts": res["counts"], "violations": res["violations"][:20]}, indent=1))
    raise typer.Exit(1 if res["total"] else 0)


@app.command()
def mcp(db: Optional[str] = None, backend: Optional[str] = None) -> None:
    """Start the MCP server on stdio."""
    from .mcp_server import build_server

    build_server(_svc(db, backend)).run("stdio")


@gold_app.command("generate")
def gold_generate(out: Path = Path("data/gold"), seed: int = 7) -> None:
    """Write the synthetic known-answer sets (documents with tagged mentions and facts, gold ontology, questions)."""
    from .evals.gold import write

    for p in write(out, seed):
        typer.echo(str(p))


@app.command("eval-knowledge")
def eval_knowledge(out: Optional[Path] = typer.Option(None, help="Write the result JSON here.")) -> None:
    """Score entity resolution, contradiction handling and summaries on the planted scenario. No model call.
    Exit code 1 if a hard gate fails."""
    from .evals import knowledge as K

    res = K.run()
    typer.echo(K.markdown(res))
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(res, indent=1))
    raise typer.Exit(0 if res["summary"]["hard_gates_passed"] else 1)


@app.command("knowledge")
def knowledge_cmd(db: Optional[str] = None, only: str = typer.Option("", help="resolution,contradiction,summaries")) -> None:
    """Run entity resolution, contradiction handling and the summary refresh over the knowledge base now."""
    from .knowledge import after_population

    svc = _svc(db, None)
    typer.echo(json.dumps(after_population(svc.store, svc.backend, [x for x in only.split(",") if x] or None), indent=1))


@app.command("eval")
def eval_cmd(domain: str = typer.Option("saas_support", help="saas_support | insurance_claims"),
             split: str = typer.Option("test", help="test | holdout"), backend: str = "heuristic",
             out: Path = Path("eval_results"), runs: int = typer.Option(1, help="Use 3 for a sampling backend; gates take the worst run."),
             baseline: Optional[Path] = typer.Option(None, help="Previous results file for the regression test."),
             gold_file: Optional[Path] = typer.Option(None, help="Gold JSON; default regenerates the synthetic set from its seed."),
             budget_usd: Optional[float] = typer.Option(None, help="Hard spend cap for the Claude backend."),
             ablations: bool = True, subsample: bool = typer.Option(True, help="Also measure stability on 85% subsamples (three more discoveries)."),
             strict: bool = typer.Option(False, help="Exit 1 unless every gate passes.")) -> None:
    """Run all five tiers and the release gates. Exit code 1 if a hard gate fails or a regression is found."""
    from .config import make_backend
    from .evals import gold as G
    from .evals import harness as H
    from .evals import run as R
    from .evals.report import summary_markdown

    g = H.Gold.load(gold_file) if gold_file else H.Gold(G.generate(domain))
    kw = {"budget_usd": budget_usd} if (backend == "claude" and budget_usd is not None) else {}
    res = R.run_all(g, lambda: make_backend(backend, **kw), H.EvalConfig(split=split, subsample=subsample), runs=runs, ablations=ablations,
                    log=lambda s: typer.echo(s, err=True))
    tag = backend if backend == "heuristic" else "claude"
    path = R.save(res, out / f"{g.data['domain']}-{split}-{tag}.json")
    typer.echo(summary_markdown(res))
    typer.echo(f"\nresults: {path}")
    bad = not res["summary"]["hard_gates_passed"] or (strict and res["summary"]["failed"])
    if baseline:
        reg = R.regression(res, json.loads(baseline.read_text()))
        typer.echo(json.dumps(reg, indent=1))
        bad = bad or reg["regressed"]
    raise typer.Exit(1 if bad else 0)


@app.command("eval-temporal")
def eval_temporal(backend: str = "heuristic", out: Path = Path("eval_results"), seed: int = 11,
                  orders: int = typer.Option(4, help="How many other arrival orders to replay."),
                  strict: bool = typer.Option(False, help="Exit 1 unless every gate passes.")) -> None:
    """Temporal correctness gates for the two time axes: nothing lost, the past reproducible, arrival order
    irrelevant, people's edits kept, as-of accuracy on both axes. Exit code 1 if a hard gate fails."""
    from .config import make_backend
    from .evals import temporal as T

    res = T.run_temporal(lambda: make_backend(backend), seed=seed, orders=orders, log=lambda s: typer.echo(s, err=True))
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"temporal-{backend}.json"
    path.write_text(json.dumps(res, indent=1))
    typer.echo(T.markdown(res))
    typer.echo(f"results: {path}")
    raise typer.Exit(1 if not res["summary"]["hard_gates_passed"] or (strict and res["summary"]["failed"]) else 0)


@app.command("eval-valid-time")
def eval_valid_time(backend: str = "claude", out: Path = Path("eval_results"),
                    sets: str = typer.Option("natural,plain", help="natural: calls as people talk; plain: the rule reader's own sentences.")) -> None:
    """How well valid time is read from wording: the rules, the model, and the model with the rules as fallback,
    on the same extracted facts. With the claude backend this makes model calls (about 200 small ones for both sets)."""
    from .config import make_backend
    from .evals import valid_time as VT

    be = make_backend(backend)
    res = [VT.run(be, s, log=lambda m: typer.echo(m, err=True)) for s in sets.split(",") if s]
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"valid-time-{backend}.json"
    path.write_text(json.dumps({"backend": getattr(be, "name", backend), "results": res}, indent=1))
    typer.echo(VT.markdown(res))
    typer.echo(f"results: {path}")


@app.command("eval-active")
def eval_active(out: Path = Path("eval_results"), split: str = typer.Option("test", help="test (seeds 11 to 15) or dev (seeds 7 to 9, used for tuning)"),
                cache: Optional[Path] = typer.Option(None, help="Keep the extracted worlds here between runs."),
                strict: bool = typer.Option(False, help="Exit 1 unless every gate passes.")) -> None:
    """Active review order against the fixed queue, least-confident-first and random, with a simulated reviewer
    on synthetic gold. No model calls."""
    from .evals import active as EA

    res = EA.run(EA.TEST_SEEDS if split == "test" else EA.DEV_SEEDS, cache)
    res["split"] = split
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"active-{split}.json"
    path.write_text(json.dumps(res, indent=1))
    typer.echo(EA.markdown(res))
    typer.echo(f"results: {path}")
    raise typer.Exit(1 if strict and any(not g["passed"] for g in res["gates"]) else 0)


@app.command()
def report(results: Path = Path("eval_results"), out: Path = Path("docs/05-evaluation-report.md")) -> None:
    """Write the evaluation report (Markdown with charts) from every results file in a directory."""
    from .evals.report import write_report

    typer.echo(str(write_report(results, out)))


bench_app = typer.Typer(no_args_is_help=True, help="Public benchmarks (data is downloaded on first use, never committed)")
app.add_typer(bench_app, name="bench")


@bench_app.command("list")
def bench_list() -> None:
    """Benchmarks, their settings and data licences."""
    from .evals.bench.registry import BENCHMARKS

    for name, spec in BENCHMARKS.items():
        typer.echo(f"{name}: settings {', '.join(spec['settings'])}; licence {spec['license']}")


@bench_app.command("run")
def bench_run(name: str, split: str = typer.Option("dev", help="dev (tuning) | test (reported; run once per frozen configuration)"),
              setting: str = "", n: Optional[int] = typer.Option(None, help="Documents (per ontology or service where that applies); default per benchmark."),
              backend: str = "claude", out: Path = Path("eval_results/bench"), tag: str = "", seed: int = 13) -> None:
    """Run one public benchmark through the pipeline and write the scores."""
    from .evals.bench.run import run

    run(name, split, n, backend, setting, seed, out, lambda s: typer.echo(s, err=True), tag)


@bench_app.command("audit")
def bench_audit(results: Path, n: int = 25, out: Optional[Path] = None) -> None:
    """Ask the judge model about a sample of a run's false positives and of its cited evidence (dialogre, redocred)."""
    from .backends.claude import ClaudeBackend
    from .evals.bench.audit import audit
    from .evals.bench.common import dump, slim
    from .evals.bench.run import FULL

    res = audit(results, ClaudeBackend(), n)
    path = out or Path("eval_results/bench") / (results.stem.removesuffix("-claude") + "-audit.json")
    dump(FULL / path.name, res)  # with the cited text; runs/ is not committed
    dump(path, slim(res, 1000))
    typer.echo(f"false positives the source supports: {res['false_positives']['supported_by_source']}/{res['false_positives']['judged']}; "
               f"facts entailed by their cited evidence: {res['evidence']['entailed_by_cited_evidence']}/{res['evidence']['judged']} -> {path}")


@bench_app.command("report")
def bench_report(results: Path = Path("eval_results/bench"), out: Path = Path("docs/07-public-benchmarks.md")) -> None:
    """Write the public benchmark report (Markdown with charts) from the result files."""
    from .evals.bench.report import write_report

    typer.echo(str(write_report(results, out)))


if __name__ == "__main__":
    app()


# ---- search and change data capture ------------------------------------------------------------------------
def _search(db: Optional[str]):
    svc = _svc(db, "heuristic")
    if not svc.search.enabled:
        typer.echo("ONTOSVC_ES_URL is not set: there is no Elasticsearch to work on", err=True)
        raise typer.Exit(2)
    return svc


@search_app.command("reindex")
def search_reindex(kinds: Optional[str] = typer.Option(None, help="Comma-separated: entities,facts,documents,chunks,schema,versions. Default: all"),
                   db: Optional[str] = None) -> None:
    """Rebuild read models from the database into new indices and switch over. Safe while the service and the stream run."""
    svc = _search(db)
    svc.search.es.ensure(["entities"])  # the meta index
    svc.search.reindex(kinds.split(",") if kinds else None, log=typer.echo)


@search_app.command("status")
def search_status(db: Optional[str] = None) -> None:
    """Index names, document counts against row counts, and how far the change stream has got."""
    typer.echo(json.dumps(_svc(db, "heuristic").search.status(), indent=2))


@search_app.command("query")
def search_query(q: str, kinds: Optional[str] = None, mode: str = "hybrid", limit: int = 10, trace: bool = False, db: Optional[str] = None) -> None:
    """Run a hybrid search from the command line (in process when Elasticsearch is not configured)."""
    r = _svc(db, "heuristic").search.search(q, kinds.split(",") if kinds else None, mode, limit, trace=trace)
    for x in r["results"]:
        typer.echo(f"{x['score']:.4f}  {x['kind']:<9} {(x.get('label') or '')[:90]}" + (f"  {x['ranks']}" if trace else ""))
    if trace:
        typer.echo(json.dumps(r["trace"], indent=2))


@cdc_app.command("setup")
def cdc_setup(connect: Optional[str] = typer.Option(None, help="Kafka Connect URL. Default: ONTOSVC_CONNECT_URL"),
              wait: int = typer.Option(60, help="Seconds to wait for the connector to run"), db: Optional[str] = None) -> None:
    """Prepare Postgres, create and fill the read models, register the Debezium connector. Run again after an upgrade."""
    import os

    from .search import cdc

    svc = _search(db)
    typer.echo(f"postgres: {cdc.prepare_postgres(svc.store)}")
    url = connect or os.environ.get("ONTOSVC_CONNECT_URL", "http://localhost:8083")
    # Register first, so the slot exists before the rebuild reads: nothing committed during the rebuild is missed.
    st = cdc.register_connector(url, cdc.connector_config(svc.store), wait)
    typer.echo(f"connector: {st['connector']['state']}, task {st['tasks'][0]['state']}")
    typer.echo(f"read models filled: {svc.search.ensure() or 'already present'}")


@cdc_app.command("run")
def cdc_run(bootstrap: Optional[str] = typer.Option(None, help="Kafka bootstrap servers. Default: ONTOSVC_KAFKA_BOOTSTRAP"),
            group: str = "onto-projector", db: Optional[str] = None) -> None:
    """Consume the change stream and keep Elasticsearch current. Runs until stopped."""
    import os

    from .search import cdc

    svc = _search(db)
    svc.search.ensure()
    cdc.run(svc.search, bootstrap or os.environ.get("ONTOSVC_KAFKA_BOOTSTRAP", "localhost:29092"), group=group, log=typer.echo)


@cdc_app.command("status")
def cdc_status(connect: Optional[str] = None, db: Optional[str] = None) -> None:
    """Connector state, replication slot lag in Postgres, and the projector's checkpoint."""
    import os

    import sqlalchemy as sa

    from .search import cdc

    svc = _search(db)
    out = {"connector": cdc.connector_status(connect or os.environ.get("ONTOSVC_CONNECT_URL", "http://localhost:8083")),
           "checkpoint": svc.search.es.checkpoint()}
    if cdc.is_postgres(svc.store):
        with svc.store.engine.connect() as c:
            row = c.execute(sa.text("SELECT active, pg_wal_lsn_diff(pg_current_wal_lsn(), confirmed_flush_lsn) AS lag_bytes "
                                    "FROM pg_replication_slots WHERE slot_name = :s"), {"s": cdc.SLOT}).first()
            out["slot"] = {"active": row[0], "lag_bytes": int(row[1] or 0)} if row else None
    typer.echo(json.dumps(out, indent=2, default=str))


@cdc_app.command("config")
def cdc_config(db: Optional[str] = None) -> None:
    """Print the Debezium connector configuration (password masked), for registering it by other means."""
    from .search import cdc

    cfg = cdc.connector_config(_svc(db, "heuristic").store)
    typer.echo(json.dumps({**cfg, "database.password": "***"}, indent=2))
