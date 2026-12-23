"""Local, asynchronous PR review workflow without OpenBot."""

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from pr_review import github, verdicts

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
REVIEWS: dict[str, dict] = {}


def _status(review_id: str, **changes) -> dict:
    review = REVIEWS[review_id]
    review.update(changes)
    return review


def start_local_review(repo: str) -> str:
    repo = (repo or "").strip()
    if not REPO_RE.fullmatch(repo):
        raise ValueError("Repository must be in owner/name format.")
    review_id = verdicts.start_review()["review_id"]
    REVIEWS[review_id] = {
        "review_id": review_id,
        "repo": repo,
        "status": "queued",
        "progress": "Review queued.",
        "error": "",
        "results": [],
    }
    return review_id


def get_local_review(review_id: str) -> dict | None:
    review = REVIEWS.get(review_id)
    return dict(review) if review else None


def _ci_status(ci: dict) -> str:
    if ci.get("failing"):
        return "red"
    if ci.get("pending"):
        return "pending"
    return "green" if ci.get("total", 0) else "unknown"


def _command(command: list[str], cwd: Path, timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(
        command,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _clone_pr(details: dict, parent: Path) -> tuple[Path | None, str]:
    git = shutil.which("git")
    if not git:
        return None, "Git is not installed or not on PATH."
    repo_dir = parent / "repo"
    clone = _command(
        [git, "clone", "--depth", "50", "--filter=blob:none", details["clone"]["repo_url"], str(repo_dir)],
        parent,
    )
    if clone.returncode:
        return None, clone.stderr.strip() or "Git clone failed."
    fetch = _command(
        [git, "fetch", "--depth", "50", "origin", details["clone"]["fetch_ref"] + ":refs/remotes/origin/pr"],
        repo_dir,
    )
    if fetch.returncode:
        return None, fetch.stderr.strip() or "Git fetch failed."
    checkout = _command([git, "checkout", "--detach", "refs/remotes/origin/pr"], repo_dir)
    if checkout.returncode:
        return None, checkout.stderr.strip() or "Git checkout failed."
    return repo_dir, ""


def _python_check(repo_dir: Path, changed_files: list[str]) -> dict:
    py_files = [p for p in changed_files if p.endswith(".py")]
    if not py_files:
        return {"kind": "blocked", "checked": "", "note": "No Python files were changed."}

    venv_dir = repo_dir / ".local-review-venv"
    venv = _command([sys.executable, "-m", "venv", str(venv_dir)], repo_dir)
    if venv.returncode:
        return {"kind": "blocked", "checked": "created a temporary Python environment",
                "note": venv.stderr.strip() or "Could not create a Python environment."}
    python = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    requirements = repo_dir / "requirements.txt"
    pyproject = repo_dir / "pyproject.toml"
    if requirements.exists():
        install = _command([str(python), "-m", "pip", "install", "-q", "-r", "requirements.txt"], repo_dir)
    elif pyproject.exists():
        install = _command([str(python), "-m", "pip", "install", "-q", "."], repo_dir)
    else:
        install = None
    if install is not None and install.returncode:
        return {"kind": "blocked", "checked": "installed Python dependencies",
                "note": install.stderr.strip() or "Dependency installation failed."}

    compile_result = _command(
        [str(python), "-m", "compileall", "-q", *py_files], repo_dir
    )
    if compile_result.returncode:
        return {"kind": "failed", "checked": "compiled changed Python files",
                "note": compile_result.stderr.strip() or "Python compilation failed."}

    tests = list(repo_dir.rglob("test_*.py")) + list(repo_dir.rglob("*_test.py"))
    if tests:
        test_result = _command([str(python), "-m", "pytest", "-q"], repo_dir)
        if test_result.returncode:
            return {"kind": "failed", "checked": "compiled changed Python files and ran pytest",
                    "note": test_result.stdout.strip()[-500:] or "pytest failed."}
        return {"kind": "passed", "checked": "compiled changed Python files and ran pytest",
                "note": ""}
    return {"kind": "passed", "checked": "compiled changed Python files", "note": ""}


def _javascript_check(repo_dir: Path, changed_files: list[str]) -> dict:
    js_files = [p for p in changed_files if p.endswith((".js", ".jsx", ".ts", ".tsx"))]
    if not js_files:
        return {"kind": "blocked", "checked": "", "note": "No JavaScript or TypeScript files were changed."}
    package = None
    for changed in js_files:
        current = (repo_dir / changed).parent
        while current != repo_dir.parent:
            if (current / "package.json").exists():
                package = current
                break
            current = current.parent
        if package is not None:
            break
    if package is None:
        return {"kind": "blocked", "checked": "", "note": "No package.json was found for the changed files."}

    npm = shutil.which("npm")
    if not npm:
        return {"kind": "blocked", "checked": "", "note": "npm is not installed or not on PATH."}
    install = _command(
        [npm, "ci" if (package / "package-lock.json").exists() else "install", "--no-audit", "--no-fund"],
        package,
    )
    if install.returncode:
        return {"kind": "blocked", "checked": "installed JavaScript dependencies",
                "note": install.stderr.strip() or "npm install failed."}
    try:
        scripts = json.loads((package / "package.json").read_text()).get("scripts", {})
    except (OSError, json.JSONDecodeError) as exc:
        return {"kind": "blocked", "checked": "", "note": f"Could not read package.json: {exc}"}
    requested = [name for name in ("test", "build", "check-types") if name in scripts]
    if not requested:
        return {"kind": "blocked", "checked": "installed JavaScript dependencies",
                "note": "No test, build, or check-types script was found."}
    for script in requested:
        result = _command([npm, "run", script], package)
        if result.returncode:
            return {"kind": "failed", "checked": f"ran npm run {script}",
                    "note": result.stderr.strip() or f"npm run {script} failed."}
    return {"kind": "passed", "checked": "ran " + ", ".join(f"npm run {s}" for s in requested),
            "note": ""}


def run_checks(details: dict) -> dict:
    """Clone one PR and run the supported checks locally."""
    try:
        with tempfile.TemporaryDirectory(prefix="pr-review-") as tmp:
            repo_dir, error = _clone_pr(details, Path(tmp))
            if not repo_dir:
                return {"kind": "blocked", "checked": "cloned the PR", "note": error}
            files = details.get("files", [])
            if any(p.endswith(".py") for p in files):
                return _python_check(repo_dir, files)
            if any(p.endswith((".js", ".jsx", ".ts", ".tsx")) for p in files):
                return _javascript_check(repo_dir, files)
            if files:
                return {"kind": "blocked", "checked": "",
                        "note": "The changed files are docs-only or unsupported; no local checks were run."}
            return {"kind": "blocked", "checked": "", "note": "GitHub returned no changed files."}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"kind": "blocked", "checked": "ran local checks",
                "note": f"Local check execution failed: {exc}"}


async def run_local_review(review_id: str, repo: str) -> None:
    """Run a review in the background and publish status in REVIEWS."""
    try:
        _status(review_id, status="running", progress="Listing pull requests...")
        listed = await asyncio.to_thread(github.list_week_prs, repo=repo, review_id=review_id)
        if "error" in listed:
            _status(review_id, status="error", progress="GitHub failed.",
                    error=listed["error"])
            verdicts.mark_review_done(review_id)
            return

        prs = listed.get("prs", [])
        _status(review_id, progress=f"Found {len(prs)} pull requests.", results=[])
        results = []
        for index, pr in enumerate(prs, start=1):
            _status(review_id, progress=f"Checking PR #{pr['number']} ({index}/{len(prs)}).")
            details = await asyncio.to_thread(github.get_pr, pr["number"], repo=repo)
            if "error" in details:
                check = {"kind": "blocked", "checked": "loaded PR details",
                         "note": details["error"]}
            else:
                check = await asyncio.to_thread(run_checks, details)

            ci = _ci_status(details.get("ci", {})) if "error" not in details else "unknown"
            kind = check["kind"]
            verdict = "PASS" if kind == "passed" else "FAIL" if kind == "failed" and ci == "green" else "BLOCKED"
            result = {
                "number": pr["number"],
                "title": pr["title"],
                "author": pr["author"],
                "url": pr["url"],
                "verdict": verdict,
                "ci": ci,
                "checked": check["checked"],
                "note": check["note"],
            }
            verdicts.record_verdict(
                pr["number"], verdict, pr["title"], pr["author"], pr["url"], ci,
                check["checked"], check["note"], review_id=review_id,
            )
            results.append(result)
            _status(review_id, results=results)

        verdicts.mark_review_done(review_id)
        _status(review_id, status="completed", progress=f"Completed {len(results)} pull requests.")
    except Exception as exc:
        verdicts.mark_review_done(review_id)
        _status(review_id, status="error", progress="Review failed.",
                error=f"{type(exc).__name__}: {exc}")
