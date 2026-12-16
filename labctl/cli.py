"""`python -m labctl`: run event profiles against the emulated network.

  python -m labctl run profiles/skeleton-link-down.yaml [--ospf tuned] [--repeat 3] [--keep]
  python -m labctl validate profiles/*.yaml
  python -m labctl report runs/<run-dir>
  python -m labctl summary runs/<run-dir> runs/<run-dir> ... [--out DIR]
  python -m labctl matrix experiments/<name>.yaml [--resume runs/<matrix-dir>]
  python -m labctl deploy [--ospf tuned] / destroy
"""
from __future__ import annotations

from pathlib import Path
from typing import Annotated, Optional

import typer

from .engine import ProfileError, check_against_lab, load_profile
from .topology import Lab, LabError

app = typer.Typer(add_completion=False, no_args_is_help=True, pretty_exceptions_enable=False,
                  help="Automated emulation of network events in a virtual topology.")

TOPOLOGY = Annotated[Path, typer.Option(help="topology file")]


@app.command()
def run(profile: Annotated[Path, typer.Argument(help="event profile (YAML)")],
        ospf: Annotated[Optional[str], typer.Option(help="OSPF profile; overrides the profile's")] = None,
        repeat: Annotated[int, typer.Option(min=1, help="run the profile N times")] = 1,
        out: Annotated[Path, typer.Option(help="directory for run results")] = Path("runs"),
        keep: Annotated[bool, typer.Option(help="leave the lab running after the (last) run")] = False,
        no_report: Annotated[bool, typer.Option("--no-report", help="skip building the report")] = False,
        topology: TOPOLOGY = Path("lab/topology.yaml")) -> None:
    """Deploy the lab, play the profile with traffic and collectors, clean up, write a report."""
    from .engine.run import RunError, run_profile
    try:
        dirs = run_profile(profile, ospf=ospf, out_dir=out, repeat=repeat, keep=keep,
                           topology=topology, report=not no_report, echo=typer.echo)
    except ProfileError as e:
        typer.echo(f"invalid profile: {e}", err=True)
        raise typer.Exit(2)
    except (RunError, LabError) as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1)
    except KeyboardInterrupt:
        typer.echo("interrupted; faults reverted, traffic stopped", err=True)
        raise typer.Exit(130)
    for d in dirs:
        typer.echo(f"done: {d}")


@app.command()
def validate(profiles: Annotated[list[Path], typer.Argument(help="event profile(s)")],
             ospf: Annotated[Optional[str], typer.Option(help="OSPF profile to check against")] = None,
             topology: TOPOLOGY = Path("lab/topology.yaml")) -> None:
    """Check profiles (schema, references, actions, targets, params, models, conditions). No lab needed."""
    bad = 0
    for path in profiles:
        try:
            profile = load_profile(path)
        except ProfileError as e:
            typer.echo(f"INVALID {e}")
            bad += 1
            continue
        problems = check_against_lab(profile, Lab.load(topology), ospf)
        if problems:
            bad += 1
            typer.echo(f"INVALID {path}:\n  " + "\n  ".join(problems))
        else:
            typer.echo(f"OK      {path}: {len(profile.events)} events, {len(profile.traffic)} flows, "
                       f"{profile.total_s:g}s of traffic")
    if bad:
        raise typer.Exit(1)


@app.command()
def report(run_dir: Annotated[Path, typer.Argument(help="a run directory")]) -> None:
    """(Re)build the report of a run from its saved data."""
    from .report import build_report
    typer.echo(build_report(run_dir))


@app.command()
def matrix(experiment: Annotated[Path, typer.Argument(help="experiment file (experiments/*.yaml)")],
           out: Annotated[Path, typer.Option(help="directory for the matrix")] = Path("runs"),
           resume: Annotated[Optional[Path], typer.Option(help="continue an interrupted matrix directory")] = None,
           report_only: Annotated[bool, typer.Option("--report-only", help="only rebuild the comparison of --resume DIR")] = False,
           topology: TOPOLOGY = Path("lab/topology.yaml")) -> None:
    """Run every (profile, variant, OSPF profile) cell of an experiment N times and compare them."""
    from .engine.matrix import run_matrix
    from .engine.run import RunError
    if report_only:
        if resume is None:
            typer.echo("--report-only needs --resume DIR", err=True)
            raise typer.Exit(2)
        from .report.matrix import build_matrix_report
        typer.echo(build_matrix_report(resume))
        return
    try:
        typer.echo(f"done: {run_matrix(experiment, out_dir=out, resume=resume, topology=topology, echo=typer.echo)}")
    except ProfileError as e:
        typer.echo(f"invalid experiment: {e}", err=True)
        raise typer.Exit(2)
    except (RunError, LabError) as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1)
    except KeyboardInterrupt:
        typer.echo("interrupted; continue with --resume", err=True)
        raise typer.Exit(130)


@app.command()
def summary(run_dirs: Annotated[list[Path], typer.Argument(help="run directories (e.g. the repeats of one profile)")],
            out: Annotated[Optional[Path], typer.Option(help="output directory (default runs/<now>-summary)")] = None) -> None:
    """Mean ± sd of every per-event metric over several runs, with box plots."""
    from datetime import datetime

    from .report.summary import build_summary
    out = out or Path("runs") / f"{datetime.now():%Y%m%d-%H%M%S}-summary"
    typer.echo(build_summary(run_dirs, out))


@app.command()
def deploy(ospf: Annotated[str, typer.Option(help="OSPF profile")] = "default",
           topology: TOPOLOGY = Path("lab/topology.yaml")) -> None:
    """Deploy the lab by hand (a run deploys it by itself)."""
    lab = Lab.load(topology)
    try:
        lab.render(ospf)
        lab.deploy()
        typer.echo(f"converged in {lab.wait_converged(90):.1f}s")
    except LabError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1)


@app.command()
def destroy(topology: TOPOLOGY = Path("lab/topology.yaml")) -> None:
    """Remove the lab (safe when nothing is deployed)."""
    lab = Lab.load(topology)
    try:
        lab.destroy()        # Lab.load found the deployed build (lab/build/deployed.json), if any
    except LabError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1)
    typer.echo(f"destroyed {lab.name}")
