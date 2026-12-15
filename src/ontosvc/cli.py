"""Command line: serve the API, ingest, run the agents, generate gold data and run evaluations."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer

app = typer.Typer(no_args_is_help=True, add_completion=False, help="Ontology service")
gold_app = typer.Typer(no_args_is_help=True, help="Synthetic gold sets")
app.add_typer(gold_app, name="gold")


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
def ingest(path: Path, db: Optional[str] = None) -> None:
    """Ingest a file or a directory of transcripts (.json, .vtt, .srt, .txt) and pages (.html, .json)."""
    from . import ingest as I

    svc = _svc(db, "heuristic")
    ids = svc.sync_directory(str(path)) if path.is_dir() else [I.ingest(svc.store, I.parse_file(path), svc.redactor)]
    typer.echo(f"ingested {len(ids)} document(s)")


@app.command()
def discover(db: Optional[str] = None, backend: Optional[str] = None, accept: bool = typer.Option(False, help="Accept the proposal without review (demo only).")) -> None:
    """Propose schema changes from the ingested documents."""
    svc = _svc(db, backend)
    run = svc.run("discovery")
    typer.echo(json.dumps({k: run[k] for k in ("status", "stats", "error")}, indent=1))
    cs = (run["stats"] or {}).get("changeset_id")
    if accept and cs:
        typer.echo(json.dumps(svc.review.decide_changeset(cs, [], "cli", accept_rest=True), indent=1, default=str))


@app.command()
def populate(db: Optional[str] = None, backend: Optional[str] = None, only_new: bool = False) -> None:
    """Extract facts against the accepted ontology."""
    run = _svc(db, backend).run("population", only_new=only_new)
    typer.echo(json.dumps({k: run[k] for k in ("status", "stats", "error")}, indent=1))


@app.command()
def export(fmt: str = typer.Argument("owl", help="owl | shacl | linkml | jsonschema | json"), db: Optional[str] = None) -> None:
    """Print the accepted ontology in an interchange format."""
    from .export import export as ex

    typer.echo(ex(_svc(db, "heuristic").store.ontology(), fmt)[0])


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


@app.command("eval")
def eval_cmd(domain: str = typer.Option("saas_support", help="saas_support | insurance_claims"),
             split: str = typer.Option("test", help="test | holdout"), backend: str = "heuristic",
             out: Path = Path("eval_results"), runs: int = typer.Option(1, help="Use 3 for a sampling backend; gates take the worst run."),
             baseline: Optional[Path] = typer.Option(None, help="Previous results file for the regression test."),
             gold_file: Optional[Path] = typer.Option(None, help="Gold JSON; default regenerates the synthetic set from its seed."),
             budget_usd: Optional[float] = typer.Option(None, help="Hard spend cap for the Claude backend."),
             ablations: bool = True, strict: bool = typer.Option(False, help="Exit 1 unless every gate passes.")) -> None:
    """Run all five tiers and the release gates. Exit code 1 if a hard gate fails or a regression is found."""
    from .config import make_backend
    from .evals import gold as G
    from .evals import harness as H
    from .evals import run as R
    from .evals.report import summary_markdown

    g = H.Gold.load(gold_file) if gold_file else H.Gold(G.generate(domain))
    kw = {"budget_usd": budget_usd} if (backend == "claude" and budget_usd is not None) else {}
    res = R.run_all(g, lambda: make_backend(backend, **kw), H.EvalConfig(split=split), runs=runs, ablations=ablations,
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


@app.command()
def report(results: Path = Path("eval_results"), out: Path = Path("docs/05-evaluation-report.md")) -> None:
    """Write the evaluation report (Markdown with charts) from every results file in a directory."""
    from .evals.report import write_report

    typer.echo(str(write_report(results, out)))


if __name__ == "__main__":
    app()
