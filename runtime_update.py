"""Offline-safe runtime update transaction. No bot imports or live clients."""
import argparse
import fcntl
import json
import logging
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tempfile

STATE = ".runtime-update"
RECOVERABLE = 10
DISABLED = 11
FATAL = 20
LOG = logging.getLogger(__name__)
# Runtime data is never part of the source checkout. Private files explicitly
# tracked by the upstream may still be updated in legacy mode.
RUNTIME = {STATE, ".git", ".venv", ".restartmsg", ".restartmsg.tmp",
           "downloads", "log.txt", "rlog.txt", "__pycache__", ".pytest_cache", ".ruff_cache"}
SOURCE_DIRS = {"bot", "web", "myjd", "sabnzbdapi", "plugins", "gen_scripts", "docs", "tests", ".github"}
ROOT_SOURCE = {"Dockerfile", "LICENSE", "README.md", "captain-definition", "docker-compose.yml",
               ".gitignore", ".gitattributes", ".dockerignore", "requirements.txt", "requirements-test.txt",
               "config_sample.py", "deployment_config.py", "runtime_update.py", "update.py",
               "start.sh", "startup_update_port.py", "setpkgs.sh", "cron_boot.py",
               "qBittorrent/config/qBittorrent.conf", "sabnzbd/SABnzbd.ini"}


class UpdateError(RuntimeError):
    pass


def command(label, args, cwd, timeout=60):
    """Never expose Git URLs or package credentials from command output."""
    try:
        return subprocess.run(args, cwd=cwd, timeout=timeout, check=True,
                              capture_output=True).stdout
    except subprocess.CalledProcessError as exc:
        raise UpdateError(f"{label} failed (exit {exc.returncode})") from None
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpdateError(f"{label} failed ({type(exc).__name__})") from None


def atomic_text(path, text):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=".write-", delete=False) as fp:
        tmp = Path(fp.name)
        fp.write(text)
        fp.flush()
        os.fsync(fp.fileno())
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def protected(name, mongo):
    parts = PurePosixPath(name).parts
    return (not parts or parts[0] in RUNTIME
            or any(p == "__pycache__" for p in parts)
            or (mongo and name == "config.py"))


def paths_in(repo):
    return {os.fsdecode(n) for n in command("Git file inventory",
            ["git", "ls-files", "-z"], repo).split(b"\0") if n}


def owned_source(name):
    parts = PurePosixPath(name).parts
    return name in ROOT_SOURCE or (len(parts) > 1 and parts[0] in SOURCE_DIRS
                                   and not protected(name, False))


def safe_path(root, name):
    p = PurePosixPath(name)
    if p.is_absolute() or ".." in p.parts or not p.parts:
        raise UpdateError("Unsafe source path")
    path = root.joinpath(*p.parts)
    # Do not follow a live symlink or overwrite an unrelated directory.
    for parent in (path, *path.parents):
        if parent == root:
            break
        if parent.is_symlink():
            raise UpdateError("Source path conflicts with a symlink")
    return path


def first_inventory(root):
    names = {name for name in ROOT_SOURCE if (root / name).is_file()}
    for directory in SOURCE_DIRS - {"plugins"}:
        base = root / directory
        if base.is_dir():
            for f in base.rglob("*"):
                if f.is_file() and "__pycache__" not in f.parts:
                    names.add(f.relative_to(root).as_posix())
    # Untracked installed plugins are user data. Keep them on the first update.
    return names


def prepare_code(root, stage, repository, branch, mongo):
    candidate = stage / "source"
    command("Git fetch/checkout", ["git", "clone", "--quiet", "--depth", "1",
            "--single-branch", "--branch", branch, "--", repository, str(candidate)], root, 90)
    actual = command("Git branch verification", ["git", "symbolic-ref", "--short", "HEAD"], candidate).decode().strip()
    if actual != branch:
        raise UpdateError("The requested upstream is not a branch")
    revision = command("Git revision verification", ["git", "rev-parse", "HEAD"], candidate).decode().strip()
    incoming = {n for n in paths_in(candidate) if not protected(n, mongo)}
    for required in ("start.sh", "update.py", "requirements.txt", "bot/__main__.py", "bot/__init__.py"):
        if required not in incoming:
            raise UpdateError("Candidate is missing a required startup file")
    for name in incoming:
        file = safe_path(candidate, name)
        if not file.is_file():
            raise UpdateError("Candidate contains an unsupported source file")
        if name.endswith(".py"):
            try:
                compile(file.read_bytes(), name, "exec")
            except (SyntaxError, ValueError):
                raise UpdateError("Candidate Python syntax check failed") from None
    command("Candidate shell syntax check", ["bash", "-n", "start.sh"], candidate)
    old = paths_in(root) if (root / ".git").exists() else first_inventory(root)
    # A private file removed from Git is retained locally. Remove retired source
    # files so stale imports cannot survive the new checkout.
    retired = {n for n in old - incoming if owned_source(n) and not protected(n, mongo)}
    exclude = candidate / ".git/info/exclude"
    with exclude.open("a", encoding="utf-8") as fp:
        fp.write(f"\n/{STATE}/\n/.restartmsg\n/.restartmsg.tmp\n")
    return candidate, incoming, retired, revision


def prepare_packages(root, state, source):
    # Install into a fresh environment at its final location. No package in the
    # currently running Python environment is upgraded or removed.
    env = Path(tempfile.mkdtemp(prefix="env-", dir=state))
    python = env / "bin/python"
    try:
        command("Package environment creation", ["uv", "venv", "--python", sys._base_executable, str(env)], root, 45)
        command("Package installation", ["uv", "pip", "install", "--python", str(python),
                "-r", str(source / "requirements.txt")], source, 180)
        command("Package consistency check", ["uv", "pip", "check", "--python", str(python)], source, 30)
        return env
    except BaseException:
        shutil.rmtree(env, ignore_errors=True)
        raise


def restore(root):
    """Restore an interrupted activation before running any bot code."""
    state = root / STATE
    journal = state / "pending.json"
    if not journal.exists():
        return
    record = json.loads(journal.read_text())
    stage = state / record["stage"]
    backup = stage / "backup"
    if not backup.is_dir():
        raise UpdateError("Update rollback backup is missing")
    for name, existed in reversed(record["paths"]):
        dest = safe_path(root, name)
        old = backup / name
        if old.exists():
            if dest.is_dir():
                shutil.rmtree(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(old, dest)
        elif not existed and dest.exists():
            if dest.is_dir():
                shutil.rmtree(dest)
            else:
                dest.unlink()
    journal.unlink()
    shutil.rmtree(stage, ignore_errors=True)
    LOG.warning("Interrupted update rolled back")


def invalidate_bytecode(root, names):
    for name in names:
        if not name.endswith(".py"):
            continue
        source = safe_path(root, name)
        cache = source.parent / "__pycache__"
        if cache.is_dir() and not cache.is_symlink():
            for compiled in cache.glob(source.stem + ".*.pyc"):
                compiled.unlink(missing_ok=True)
        source.with_suffix(".pyc").unlink(missing_ok=True)


def activate(root, state, stage, candidate, incoming, retired, env):
    backup = stage / "backup"
    backup.mkdir()
    changes = [(n, candidate / n) for n in sorted(incoming) if n != "start.sh"]
    changes.extend((n, None) for n in sorted(retired))
    if candidate:
        changes.append((".git", candidate / ".git"))
        # Replace the entrypoint last so interrupted updates retain recovery.
        changes.append(("start.sh", candidate / "start.sh"))
    if env:
        pointer = stage / "active-env"
        pointer.write_text(env.name + "\n", encoding="utf-8")
        changes.append((f"{STATE}/active-env", pointer))

    previous = []
    for name, src in changes:
        dest = safe_path(root, name)
        if dest.exists() and dest.is_dir() and name != ".git":
            raise UpdateError("Source update conflicts with an existing directory")
        if src is not None:
            # Validate missing or non-directory ancestors before changing files.
            for parent in dest.parents:
                if parent == root:
                    break
                if parent.exists() and not parent.is_dir():
                    raise UpdateError("Source update conflicts with an existing file")
        previous.append((name, dest.exists()))
    # Keep independent recovery code even if the updater itself is replaced.
    shutil.copy2(__file__, state / "recover.py")
    atomic_text(state / "pending.json", json.dumps({"stage": stage.name, "paths": previous}))
    try:
        for (name, src), (_, existed) in zip(changes, previous):
            dest = root / name
            old = backup / name
            if existed:
                old.parent.mkdir(parents=True, exist_ok=True)
                if name == ".git":
                    os.replace(dest, old)
                else:
                    # Copy atomically to the backup before changing the live file.
                    with tempfile.NamedTemporaryFile(dir=old.parent, delete=False) as fp:
                        tmp = Path(fp.name)
                    shutil.copy2(dest, tmp)
                    os.replace(tmp, old)
            if src is not None:
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(src, dest)
            elif existed:
                dest.unlink()
        (state / "pending.json").unlink()
    except BaseException:
        restore(root)
        raise


def cleanup_staging(state):
    active = state / "active-env"
    selected = active.read_text().strip() if active.is_file() else ""
    running = Path(sys.executable).parent.parent
    for path in (*state.glob("stage-*"), *state.glob("env-*")):
        if path.name != selected and path != running and path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)


def update_release(root, repository, branch, packages, mongo):
    """Prevent overlapping updates to the same installation."""
    state = root / STATE
    try:
        state.mkdir(mode=0o700, exist_ok=True)
        with (state / "lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                LOG.error("Another runtime update is already active; startup stopped")
                return FATAL
            return _update_release(root, repository, branch, packages, mongo, state)
    except OSError as exc:
        LOG.error("Runtime update preparation failed (%s)", type(exc).__name__)
        return FATAL if (state / "pending.json").exists() else RECOVERABLE


def _update_release(root, repository, branch, packages, mongo, state):
    """Return a restart outcome and retain the prior release on ordinary failure."""
    try:
        restore(root)
        cleanup_staging(state)
        stage = Path(tempfile.mkdtemp(prefix="stage-", dir=state))
    except Exception as exc:
        LOG.error("Runtime update preparation failed (%s)", type(exc).__name__)
        return FATAL if (state / "pending.json").exists() else RECOVERABLE
    env = None
    result = {"status": "skipped", "git": "skipped", "packages": "skipped"}
    try:
        candidate, incoming, retired = None, set(), set()
        if repository:
            candidate, incoming, retired, revision = prepare_code(root, stage, repository, branch, mongo)
            result.update(git="applied", revision=revision)
        if packages:
            env = prepare_packages(root, state, candidate or root)
            result["packages"] = "installed"
        if candidate:
            invalidate_bytecode(root, incoming | retired)
        if candidate or env:
            activate(root, state, stage, candidate, incoming, retired, env)
            result["status"] = "applied"
        LOG.info("Runtime update: %s; Git: %s; packages: %s",
                 result["status"], result["git"], result["packages"])
        code = 0
    except Exception as exc:
        if (state / "pending.json").exists():
            # Rollback itself failed. Do not launch a potentially mixed version.
            LOG.error("Runtime update rollback incomplete; startup stopped")
            return FATAL
        reason = str(exc) if isinstance(exc, UpdateError) else type(exc).__name__
        LOG.warning("Runtime update failed: %s. Previous release retained", reason)
        result = {"status": "failed", "git": "retained", "packages": "retained", "reason": reason}
        code = RECOVERABLE
    finally:
        if not (state / "pending.json").exists():
            shutil.rmtree(stage, ignore_errors=True)
            if env and result["status"] != "applied":
                shutil.rmtree(env, ignore_errors=True)
    try:
        atomic_text(state / "result.json", json.dumps(result))
    except OSError:
        LOG.warning("Runtime update outcome could not be saved")
    # Old staging environments are no longer needed after a completed switch.
    if env and code == 0:
        try:
            cleanup_staging(state)
        except OSError:
            LOG.warning("Obsolete staging cleanup deferred")
    return code


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--recover", action="store_true", required=True)
    parser.parse_args()
    root = Path.cwd()
    state = root / STATE
    with (state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        restore(root)
        cleanup_staging(state)
