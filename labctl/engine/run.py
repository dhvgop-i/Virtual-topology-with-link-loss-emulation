"""One `labctl run`: deploy, baseline traffic, play the profile, cool down, collect, clean up,
report (docs/CONTRACTS.md, sections 8 and 9).

Timeline of a run (all on the host clock):

    traffic_start ── baseline ──> t0 ──── profile duration ────> t_end ── cooldown ──> traffic_end
                                  (events; t = 0 in the profile)

Cleanup runs on every exit, Ctrl+C included: revert every fault, stop traffic and collectors,
copy the FRR logs and configs, destroy the lab (unless --keep), write meta.json.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import socket
import subprocess
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from ..collect import Collector
from ..faults import FaultInjector, JsonlLog
from ..topology import Lab, LabError
from ..traffic import IperfFlow, PingProbe
from .logs import JsonlWriter, MetricsLog
from .scheduler import Scheduler
from .schema import Profile, ProfileError, load_profile
from .validate import check_against_lab

FIRST_PORT = 5201
TRAFFIC_LEAD_S = 1.5          # collectors start, then traffic, this much later


class RunError(RuntimeError):
    """The run could not start or failed (`run_dir` = its directory, when it has one)."""

    def __init__(self, msg: str, run_dir: Path | None = None):
        super().__init__(msg)
        self.run_dir = run_dir


def run_profile(profile_path: str | Path, *, ospf: str | None = None, out_dir: str | Path = "runs",
                repeat: int = 1, keep: bool = False, topology: str | Path = "lab/topology.yaml",
                report: bool = True, echo: Callable[[str], None] = print) -> list[Path]:
    """Run a profile `repeat` times; returns the run directories. With repeat > 1, a failed run
    doesn't stop the others, and a summary of all of them is written (labctl.report.summary);
    RunError is raised at the end if any failed."""
    echo = _safe(echo)
    profile = load_profile(profile_path)
    lab = Lab.load(topology)
    problems = check_against_lab(profile, lab, ospf)
    if problems:
        raise ProfileError(f"{profile_path}:\n  " + "\n  ".join(problems))
    dirs, failed = [], []
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for i in range(1, repeat + 1):
        if repeat > 1:
            echo(f"--- run {i} of {repeat} ---")
        try:
            dirs.append(run_once(profile, Path(profile_path), lab, ospf=ospf, out_dir=Path(out_dir),
                                 index=i if repeat > 1 else None, keep=keep and i == repeat,
                                 report=report, echo=echo))
        except RunError as e:
            if repeat == 1 or e.run_dir is None:
                raise
            dirs.append(e.run_dir)
            failed.append(f"{e.run_dir.name}: {e}")
    if repeat > 1 and report:
        from ..report.summary import build_summary
        try:
            echo(f"summary: {build_summary(dirs, Path(out_dir) / f'{stamp}-{profile.name}-summary')}")
        except Exception as e:                           # a broken summary must not hide the runs
            echo(f"summary failed: {type(e).__name__}: {e}")
    if failed:
        raise RunError(f"{len(failed)} of {repeat} runs failed:\n  " + "\n  ".join(failed))
    return dirs


def run_once(profile: Profile, profile_path: Path, lab: Lab, *, ospf: str | None, out_dir: Path,
             index: int | None, keep: bool, report: bool, echo: Callable[[str], None],
             reuse: bool = False) -> Path:
    """One run. With `reuse`, a lab that is already deployed with the same OSPF profile and
    medium overrides, and has every baseline in force, is used as it is (no redeploy)."""
    ospf = ospf or profile.ospf_profile or "default"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir = out_dir / f"{stamp}-{profile.name}{f'-{index}' if index else ''}"
    (run_dir / "raw").mkdir(parents=True, exist_ok=False)
    shutil.copy2(profile_path, run_dir / "profile.yaml")
    meta = _initial_meta(profile, profile_path, lab, ospf, index)
    _write_meta(run_dir, meta)
    echo(f"run directory: {run_dir}")
    deployed = False
    log_offsets: dict[str, int] = {}
    try:
        overrides = lab._check_overrides(profile.medium_overrides)
        prio = lab.topo.control_priority if profile.control_priority is None else profile.control_priority
        meta["control_priority"] = prio
        if reuse and lab.deployed_config() == (ospf, overrides, prio) and _baselines_ok(lab, ospf, overrides, prio):
            echo(f"reusing the deployed {lab.name} (OSPF profile {ospf})")
            deployed = meta["reused_lab"] = True
        else:
            lab.render(ospf, profile.medium_overrides, prio)
            echo(f"deploying {lab.name} (OSPF profile {ospf}) ...")
            deployed = True
            lab.deploy()
        meta["converged_s"] = round(lab.wait_converged(90), 2)
        log_offsets = {r: _size(lab.frr_log(r)) for r in lab.routers}
        echo(f"converged in {meta['converged_s']:.1f}s")
        meta["media"] = lab.effective_media()
        if any(getattr(t, "congestion", None) == "bbr" for t in profile.traffic):
            lab.ensure_congestion_control("bbr")
        asyncio.run(_play(profile, lab, run_dir, meta, ospf, echo))
        meta["status"] = "ok"
    except KeyboardInterrupt:
        meta["status"] = "interrupted"
        echo("interrupted: cleaning up ...")
        raise
    except Exception as e:
        meta["status"], meta["error"] = "failed", f"{type(e).__name__}: {e}"
        echo(f"run failed: {meta['error']}")
        raise RunError(meta["error"], run_dir) from e
    finally:
        _finish(lab, run_dir, meta, deployed=deployed, keep=keep, echo=echo, log_offsets=log_offsets)
        if report and (run_dir / "events.jsonl").exists():
            try:
                from ..report import build_report
                echo(f"report: {build_report(run_dir)}")
            except Exception as e:                       # a broken report must not hide the run
                echo(f"report failed: {type(e).__name__}: {e}")
    return run_dir


async def _play(profile: Profile, lab: Lab, run_dir: Path, meta: dict, ospf: str,
                echo: Callable[[str], None]) -> None:
    events = JsonlLog(run_dir / "events.jsonl")
    metrics = MetricsLog(run_dir / "metrics.jsonl")
    state = JsonlWriter(run_dir / "state.jsonl")
    inj = FaultInjector(lab, events)
    collector = Collector(lab, state, bfd=lab.topo.ospf_profiles[ospf].bfd is not None)
    flows, tasks = [], []
    scheduler_task = None
    try:
        await collector.start()
        traffic_start = time.time() + TRAFFIC_LEAD_S
        t0 = traffic_start + profile.baseline
        meta.update(traffic_start=traffic_start, t0=t0, t_end=t0 + profile.duration,
                    traffic_end=traffic_start + profile.total_s)
        _write_meta(run_dir, meta)
        port = FIRST_PORT
        for t in profile.traffic:
            start, length = profile.flow_window(t)
            if t.type == "ping":
                flows.append(PingProbe(t, lab, metrics, run_dir / "raw", traffic_start + start, length))
            else:
                flows.append(IperfFlow(t, lab, metrics, run_dir / "raw", traffic_start + start, length, port))
                meta["flows"][t.id]["port"] = port
                port += 1
        tasks = [asyncio.create_task(f.run(), name=f"flow-{f.flow.id}") for f in flows]
        echo(f"baseline {profile.baseline:g}s, profile {profile.duration:g}s, cooldown {profile.cooldown:g}s "
             f"(total {profile.total_s:g}s)")
        scheduler = Scheduler(profile, inj, events, t0, state=collector)
        scheduler_task = asyncio.create_task(scheduler.run(), name="scheduler")
        await scheduler_task
        echo("profile done; cooling down ...")
        # Flows end by themselves at traffic_end; allow for iperf3's own shutdown.
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=max(0.0, meta["traffic_end"] - time.time()) + 30)
    finally:
        if scheduler_task is not None and not scheduler_task.done():
            scheduler_task.cancel()
            await asyncio.gather(scheduler_task, return_exceptions=True)
        await inj.revert_all()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await collector.stop()
        meta["collector"] = collector.stats()
        for f in flows:
            entry = meta["flows"][f.flow.id]
            if isinstance(f, IperfFlow):
                entry.update(attempts=f.attempts, errors=f.errors[-20:])
            elif f.acct is not None:
                entry.update(replies=f.acct.replies, lost=f.acct.lost)
        for log in (events, metrics, state):
            log.close()


def _finish(lab: Lab, run_dir: Path, meta: dict, *, deployed: bool, keep: bool,
            echo: Callable[[str], None], log_offsets: dict[str, int] | None = None) -> None:
    meta["ended"] = time.time()
    if deployed and lab.build_dir is not None:
        for r in lab.routers:                   # this run's part of the log (a reused lab's log goes on)
            try:
                with open(lab.frr_log(r), "rb") as src, open(run_dir / "raw" / f"frr-{r}.log", "wb") as dst:
                    src.seek((log_offsets or {}).get(r, 0))
                    shutil.copyfileobj(src, dst)
            except OSError:
                pass
        try:
            lab.copy_config_to(run_dir)
        except (OSError, LabError):
            pass
        if keep:
            echo("lab kept running (--keep); remove it with `labctl destroy`")
        else:
            try:
                lab.destroy()
                echo("lab destroyed")
            except LabError as e:
                meta.setdefault("cleanup_errors", []).append(str(e))
                echo(f"destroy failed: {e}")
    _write_meta(run_dir, meta)


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _baselines_ok(lab: Lab, ospf: str, overrides: dict[str, str], prio: bool) -> bool:
    """The deployed lab's state (build dir, overrides) is picked up, then every link's netem
    is compared with its baseline: anything left over from an earlier run means redeploy."""
    lab.ospf_profile, lab.build_dir = ospf, lab.lab_dir / "build" / ospf
    lab.medium_overrides, lab.control_priority = overrides, prio
    try:
        return lab.check_baselines() == []
    except LabError:
        return False


def _safe(echo: Callable[[str], None]) -> Callable[[str], None]:
    """Progress output must never break cleanup (e.g. a closed pipe after Ctrl+C)."""
    def safe(msg: str) -> None:
        try:
            echo(msg)
        except Exception:
            pass
    return safe


# --- meta.json ----------------------------------------------------------------------------------
def _initial_meta(profile: Profile, profile_path: Path, lab: Lab, ospf: str, index: int | None) -> dict:
    repo = lab.lab_dir.parent
    return {
        "profile": profile.name,
        "profile_file": str(profile_path),
        "description": profile.description.strip(),
        "seed": profile.seed,
        "ospf_profile": ospf,
        "medium_overrides": profile.medium_overrides,
        "baseline_s": profile.baseline, "duration_s": profile.duration, "cooldown_s": profile.cooldown,
        "repeat": index,
        "host": socket.gethostname(),
        "git": _git(repo),
        "fingerprint": _fingerprint(repo),
        "media": lab.effective_media(),
        "flows": {t.id: t.model_dump(mode="json") for t in profile.traffic},
        "started": time.time(),
        "status": "running",
    }


def _write_meta(run_dir: Path, meta: dict) -> None:
    tmp = run_dir / "meta.json.tmp"
    tmp.write_text(json.dumps(meta, indent=2, default=str) + "\n")
    tmp.replace(run_dir / "meta.json")


def _git(repo: Path) -> dict:
    def git(*args: str) -> str | None:
        try:
            res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return res.stdout.strip() if res.returncode == 0 else None
    commit = git("rev-parse", "HEAD")
    status = git("status", "--porcelain", "--untracked-files=no")
    return {"commit": commit, "dirty": bool(status) if status is not None else None}


def _fingerprint(repo: Path) -> str | None:
    script = repo / "setup" / "verify.sh"
    try:
        res = subprocess.run([str(script), "--fingerprint-only"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return res.stdout
