"""TPTP conversion and ATP backends (Vampire, Twee, Zipperposition) for free-algebra search.

LADR theories are converted with the LADR ``ladr_to_tptp`` binary (located via
``pyp9m4.BinaryResolver``) using ordinary ``subprocess`` pipes. ``LadrToTptp.run``
is not used: on Windows it drives the child through asyncio Proactor pipes, which
can deliver empty stdin/stdout once other solvers (especially Cygwin Vampire) are
running. Infix ``<=`` is sometimes left as infix in FOF formulas; we rewrite those
atoms to the ``tptp1/2`` predicate that the converter already uses in CNF.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import subprocess
import sys
import signal
import tempfile
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from pyp9m4 import BinaryResolver

logger = logging.getLogger(__name__)

_SZS_STATUS_RE = re.compile(r"%\s*SZS\s+status\s+(\w+)", re.IGNORECASE)
_PROVED_STATUSES = frozenset({"Theorem", "Unsatisfiable"})
_TPTP_FORMULA_RE = re.compile(r"(?:fof|cnf|tff|thf)\s*\(", re.IGNORECASE)
_UNSAT_LINE_RE = re.compile(r"(?m)^\s*unsat\s*$")
# Twee (without --tstp) reports ``RESULT: Theorem (the conjecture is true).``
_TWEE_RESULT_RE = re.compile(r"(?m)^RESULT:\s*(Theorem|Unsatisfiable)\b")


def _find_term_left(s: str, end: int) -> tuple[int, int]:
    i = end - 1
    while i >= 0 and s[i].isspace():
        i -= 1
    if i < 0:
        raise ValueError("missing left operand of <=")
    if s[i] == ")":
        depth = 0
        while i >= 0:
            if s[i] == ")":
                depth += 1
            elif s[i] == "(":
                depth -= 1
                if depth == 0:
                    j = i - 1
                    while j >= 0 and (s[j].isalnum() or s[j] == "_"):
                        j -= 1
                    return j + 1, end
            i -= 1
        raise ValueError("unbalanced parentheses in left operand of <=")
    j = i
    while j >= 0 and (s[j].isalnum() or s[j] == "_"):
        j -= 1
    return j + 1, end


def _find_term_right(s: str, start: int) -> tuple[int, int]:
    i = start
    n = len(s)
    while i < n and s[i].isspace():
        i += 1
    if i >= n:
        raise ValueError("missing right operand of <=")
    j = i
    while j < n and (s[j].isalnum() or s[j] == "_"):
        j += 1
    if j < n and s[j] == "(":
        depth = 0
        while j < n:
            if s[j] == "(":
                depth += 1
            elif s[j] == ")":
                depth -= 1
                if depth == 0:
                    return start, j + 1
            j += 1
        raise ValueError("unbalanced parentheses in right operand of <=")
    return start, j


def replace_infix_le(tptp: str, pred: str = "tptp1") -> str:
    """Rewrite remaining infix ``<=`` atoms to ``pred(Left,Right)`` (skip ``<=>``).

    ``%`` comment lines are left untouched.
    """
    if "\n" in tptp:
        return "\n".join(
            line if line.lstrip().startswith("%") else replace_infix_le(line, pred)
            for line in tptp.split("\n")
        )
    out: list[str] = []
    i = 0
    while True:
        k = tptp.find("<=", i)
        if k < 0:
            out.append(tptp[i:])
            break
        if k + 2 < len(tptp) and tptp[k + 2] == ">":
            out.append(tptp[i : k + 3])
            i = k + 3
            continue
        left_start, left_end = _find_term_left(tptp, k)
        _right_start, right_end = _find_term_right(tptp, k + 2)
        out.append(tptp[i:left_start])
        left = tptp[left_start:left_end].strip()
        right = tptp[_right_start:right_end].strip()
        out.append(f"{pred}({left},{right})")
        i = right_end
    return "".join(out)


_LADR_TO_TPTP_EXE: Path | None = None
_LADR_TO_TPTP_TIMEOUT_S = 60.0


def _ladr_to_tptp_executable() -> Path:
    """Resolve ``ladr_to_tptp`` once (pyp9m4 may download the LADR tools)."""
    global _LADR_TO_TPTP_EXE
    if _LADR_TO_TPTP_EXE is None:
        _LADR_TO_TPTP_EXE = BinaryResolver().resolve("ladr_to_tptp")
    return _LADR_TO_TPTP_EXE


def _conversion_failure_detail(stdout: str, stderr: str, exit_code: int | None) -> str:
    """Prefer LADR diagnostics. Parse errors often go to stdout; exit 1 is normal."""
    err = stderr.strip()
    if err:
        return f": {err}"
    out = stdout.strip()
    if out:
        snippet = out if len(out) <= 400 else f"{out[:400]}…"
        return f": {snippet}"
    return f" (exit {exit_code})"


def convert_ladr_to_tptp(ladr_text: str) -> str:
    """Convert a LADR/Prover9 theory to TPTP FOF/CNF and fix infix ``<=``.

    Invokes ``ladr_to_tptp`` with ``subprocess.run`` (blocking pipes). The binary
    always ``exit(1)`` even on success, so only missing TPTP formulas are a failure.
    """
    payload = ladr_text if ladr_text.endswith("\n") else f"{ladr_text}\n"
    try:
        completed = subprocess.run(
            [os.fspath(_ladr_to_tptp_executable())],
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_LADR_TO_TPTP_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"ladr_to_tptp timed out after {_LADR_TO_TPTP_TIMEOUT_S:g}s"
        ) from exc
    stdout = (completed.stdout or "").strip()
    if not stdout or not _TPTP_FORMULA_RE.search(stdout):
        raise RuntimeError(
            "ladr_to_tptp produced no usable TPTP formulas"
            + _conversion_failure_detail(stdout, completed.stderr or "", completed.returncode)
        )
    return replace_infix_le(stdout, pred=_le_predicate_name(stdout))


_LE_MAPPING_RE = re.compile(r"(?m)^%\s*\(arity 2\)\s+<=\s+(\w+)\s*$")


def _le_predicate_name(tptp: str) -> str:
    """Return the predicate ``ladr_to_tptp`` chose for ``<=``.

    The converter renames illegal symbols to ``tptp0``, ``tptp1``, ... in order of
    first appearance and lists the mapping in a ``%`` header. Infix ``<=`` atoms
    that it leaves behind must use that same name, otherwise ``<=`` collides
    with e.g. ``\\`` (also binary) and Vampire rejects the problem as ill-sorted.
    """
    match = _LE_MAPPING_RE.search(tptp)
    if match:
        return match.group(1)
    used = {int(n) for n in re.findall(r"\btptp(\d+)\b", tptp)}
    return f"tptp{max(used, default=-1) + 1}"


def parse_szs_status(line: str) -> str | None:
    match = _SZS_STATUS_RE.search(line)
    return match.group(1) if match else None


def _output_shows_proof(text: str) -> bool:
    """True if output reports a proof (SZS Theorem/Unsatisfiable, or smtcomp ``unsat``).

    Portfolio modes (e.g. Vampire ``casc``) may emit several SZS lines; a later
    ``Theorem`` still counts even if an earlier strategy reported ``GaveUp``.
    """
    if any(status in _PROVED_STATUSES for status in _SZS_STATUS_RE.findall(text)):
        return True
    if _TWEE_RESULT_RE.search(text) is not None:
        return True
    return _UNSAT_LINE_RE.search(text) is not None


# ICRP_TPTP_TMP (set by the HPC image/job scripts) lets the code live on a read-only path.
_TPTP_TMP = (
    Path(os.environ["ICRP_TPTP_TMP"])
    if os.environ.get("ICRP_TPTP_TMP")
    else Path(__file__).resolve().parent / ".tptp_tmp"
)


def _expand_win_path(path: Path) -> Path:
    """Resolve 8.3 short names (``U28409~1``) that Cygwin mishandles."""
    path = Path(os.path.abspath(path))
    if sys.platform != "win32":
        return path
    import ctypes

    probe = path if path.exists() else path.parent
    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetLongPathNameW(str(probe), buffer, 32768)
    if not length:
        return path
    long_probe = Path(buffer.value)
    if probe == path:
        return long_probe
    return long_probe / path.name


def _tptp_temp_dir() -> Path:
    """Gitignored workspace dir with a long Windows path (no ``~`` short names)."""
    _TPTP_TMP.mkdir(parents=True, exist_ok=True)
    return _expand_win_path(_TPTP_TMP)


def _posix_path(path: Path) -> str:
    """Forward-slash long path. Cygwin Vampire mishandles backslashes and ``~`` names."""
    return str(_expand_win_path(path)).replace("\\", "/")


def _cygwin_env() -> dict[str, str]:
    """Point Cygwin Vampire's temp dir at the long-path workspace folder."""
    env = os.environ.copy()
    tmp = _posix_path(_tptp_temp_dir())
    env["TMP"] = tmp
    env["TEMP"] = tmp
    env["TMPDIR"] = tmp
    return env


@dataclass(frozen=True, slots=True)
class TptpProverSpec:
    """How to invoke a TPTP ATP that reports SZS status / smtcomp unsat."""

    name: str
    executable: str
    argv_builder: Callable[[str, float, str | None], list[str]]
    """``(problem_path, timeout_s, proof_file | None) -> argv`` including the executable."""
    posix_paths: bool = False
    wants_proof_file: bool = False
    base_axioms_only: bool = False
    """Give this prover only the base axioms (no seed lemmas / proved lemmas)."""


def _vampire_argv(problem: str, timeout_s: float, proof_file: str | None = None) -> list[str]:
    limit = max(1, int(timeout_s))
    argv = [
        "vampire",
        "--mode",
        "casc",
        "--input_syntax",
        "tptp",
        "--time_limit",
        str(limit),
        "--proof",
        "off",
    ]
    if proof_file:
        argv.extend(["--print_proofs_to_file", proof_file])
    argv.append(problem)
    return argv


# Named Twee heuristic variants: ``twee:NAME`` / ``twee-base:NAME`` add these flags
# (flags from ``twee --expert-help``). Used for the long runs on leftover equations.
TWEE_VARIANTS: dict[str, list[str]] = {
    # Tried on #23/#26/#31 (base axioms, 120 s, 8-core box under load, so timings are noisy):
    # flip solved all three and was never slower than the default; kbo0 and dist solved
    # 2-3 of 3; random-mode/--max-term-size 30/--goal-heuristic/--no-flatten-goal were worse.
    "flip": ["--flip-ordering"],
    "kbo0": ["--kbo-weight0"],
    "dist": ["--distributivity-heuristic"],
}


def _twee_argv_with(extra: Sequence[str]) -> Callable[[str, float, str | None], list[str]]:
    def build(problem: str, timeout_s: float, proof_file: str | None = None) -> list[str]:
        # Twee is single-threaded and unlimited by default; --max-time makes it stop by
        # itself at the same limit Vampire gets (Python still kills it as a backstop).
        del proof_file
        limit = max(1, int(timeout_s))
        return ["twee", "--quiet", "--no-proof", "--max-time", str(limit), *extra, problem]

    return build


_twee_argv = _twee_argv_with(())


def twee_executable(twee_bin: str | None = None) -> str | None:
    """Locate Twee: explicit *twee_bin*, else ``$TWEE_BIN``, else ``twee`` on ``PATH``."""
    candidate = twee_bin or os.environ.get("TWEE_BIN") or "twee"
    if os.sep in candidate or (os.altsep and os.altsep in candidate):
        path = Path(candidate).expanduser()
        return str(path) if path.is_file() and os.access(path, os.X_OK) else None
    return shutil.which(candidate)


def _zipperposition_argv(problem: str, timeout_s: float, proof_file: str | None = None) -> list[str]:
    # Zipperposition's --timeout uses Unix signals and crashes on Windows
    # (Sys.signal: unavailable signal). Enforce the limit in Python instead.
    del timeout_s, proof_file
    return ["zipperposition", "-i", "tptp", "-o", "tptp", problem]


# Provers that ``include=None`` ("auto") picks up. Twee is opt-in (``--tptp-provers
# vampire,twee``) so that old "auto" commands do not silently start a second
# prover process per equation (twice the CPUs) on machines where Twee is installed.
_AUTO_PROVERS = frozenset({"vampire", "zipperposition"})


def discover_tptp_provers(
    *,
    include: Sequence[str] | None = None,
    twee_bin: str | None = None,
) -> list[TptpProverSpec]:
    """Return Vampire/Twee/Zipperposition specs for binaries that can be found.

    *include* restricts names (case-insensitive). ``None`` means Vampire and
    Zipperposition (Twee must be requested by name). Twee is located with
    :func:`twee_executable` (*twee_bin*, ``$TWEE_BIN``, ``PATH``); the others on ``PATH``.
    """
    wanted = None if include is None else [n.strip().lower() for n in include if n.strip()]
    known = {"vampire", "zipperposition", "twee", "twee-base"}
    names: list[str] = []
    for name in (wanted if wanted is not None else sorted(_AUTO_PROVERS)):
        base, _, variant = name.partition(":")
        if base in ("twee", "twee-base") and variant:
            if variant not in TWEE_VARIANTS:
                logger.warning("unknown Twee variant %r (known: %s)", variant, ", ".join(sorted(TWEE_VARIANTS)))
                continue
        elif name not in known:
            logger.warning("unknown TPTP prover requested: %s", name)
            continue
        if name not in names:
            names.append(name)
    found: list[TptpProverSpec] = []
    for name in names:
        base, _, variant = name.partition(":")
        if base == "vampire":
            exe, builder, flags = "vampire", _vampire_argv, {"posix_paths": True, "wants_proof_file": True}
        elif base == "zipperposition":
            exe, builder, flags = "zipperposition", _zipperposition_argv, {}
        else:  # twee, twee-base (Twee on the base axioms alone: no seeds or proved lemmas;
            # much faster on some equations, e.g. #32: 3 s vs 72 s with the 10k seeds)
            exe = "twee"
            builder = _twee_argv_with(TWEE_VARIANTS[variant] if variant else ())
            flags = {"base_axioms_only": base == "twee-base"}
        path = twee_executable(twee_bin) if exe == "twee" else shutil.which(exe)
        if path is None:
            if wanted is not None:
                logger.warning("requested TPTP prover %s not found (PATH / TWEE_BIN / --twee-bin)", name)
            continue
        found.append(
            TptpProverSpec(
                name=name,
                executable=path,
                argv_builder=lambda problem, timeout, proof, _b=builder: _b(problem, timeout, proof),
                **flags,
            )
        )
    return found


def _linux_descendants(pid: int) -> list[int]:
    """PIDs of all descendants of *pid* (Linux ``/proc``; empty elsewhere)."""
    children: dict[int, list[int]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return []
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", "rb") as handle:
                stat = handle.read()
            ppid = int(stat[stat.rindex(b")") + 2 :].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(ppid, []).append(int(entry))
    found: list[int] = []
    stack = [pid]
    while stack:
        for child in children.get(stack.pop(), []):
            found.append(child)
            stack.append(child)
    return found


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """Kill *proc* and everything it forked (e.g. Vampire's casc strategy children)."""
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
        )
    else:
        # Freeze the leader so it cannot fork while we collect its descendants, then
        # kill the whole tree. The prover stays in our process group/session, so
        # Ctrl-C, SIGHUP from screen and Slurm signals still reach it as before.
        try:
            os.kill(proc.pid, signal.SIGSTOP)
        except (ProcessLookupError, PermissionError):
            pass
        for pid in [*_linux_descendants(proc.pid), proc.pid]:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        logger.debug("process %s did not exit after kill", proc.pid)


def write_tptp_problem(tptp_text: str, prefix: str = "problem_") -> Path:
    """Write *tptp_text* to a fresh ``.p`` file in the TPTP scratch dir; caller deletes it."""
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        suffix=".p",
        prefix=prefix,
        dir=_tptp_temp_dir(),
        delete=False,
    ) as handle:
        handle.write(tptp_text)
        if not tptp_text.endswith("\n"):
            handle.write("\n")
        return Path(handle.name)


async def try_prove_tptp(
    prover: TptpProverSpec,
    tptp_text: str,
    *,
    timeout_s: float,
    problem_path: Path | None = None,
) -> bool:
    """Run *prover* on *tptp_text*; return True iff the output indicates a proof.

    If *problem_path* is given, that already-written problem file is used (and left
    in place for the caller to delete), so several provers can race on one file.
    Cancelling the awaiting task kills the prover and all its child processes.
    """
    own_problem = problem_path is None
    if problem_path is None:
        problem_path = write_tptp_problem(tptp_text, prefix=f"{prover.name.replace(':', '_')}_")
    stem = problem_path.with_suffix("")
    proof_path = Path(f"{stem}.{prover.name.replace(':', '_')}.proof") if prover.wants_proof_file else None
    safe_name = prover.name.replace(":", "_")
    out_path = Path(f"{stem}.{safe_name}.out")
    problem_arg = _posix_path(problem_path) if prover.posix_paths else str(problem_path)
    proof_arg = _posix_path(proof_path) if proof_path is not None else None
    argv = [prover.executable, *prover.argv_builder(problem_arg, timeout_s, proof_arg)[1:]]

    proc: subprocess.Popen[bytes] | None = None
    lock = threading.Lock()
    stopped = False  # set once the race is over; run() must not start a process after that
    try:
        env = _cygwin_env() if prover.posix_paths else None

        def run() -> bytes:
            nonlocal proc
            # Create the process on this worker thread so Windows uses ordinary
            # pipes, not the asyncio Proactor overlapped handles that stall
            # Cygwin Vampire's casc fork.
            with lock:
                if stopped:
                    return b""
                proc = subprocess.Popen(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=env,
                )
            stdout, stderr = proc.communicate(timeout=timeout_s)
            return (stdout or b"") + (stderr or b"")

        try:
            stdout = await asyncio.to_thread(run)
        except subprocess.TimeoutExpired:
            logger.warning("%s timed out after %ss", prover.name, timeout_s)
            return False
        chunks = [stdout.decode("utf-8", errors="replace")]
        if proof_path is not None and proof_path.exists():
            try:
                chunks.append(proof_path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                pass
        if out_path.exists():
            try:
                chunks.append(out_path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                pass
        return _output_shows_proof("\n".join(chunks))
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("%s failed", prover.name)
        return False
    finally:
        with lock:
            stopped = True
            victim = proc
        if victim is not None:
            # Kill synchronously: awaiting here could be interrupted by a second
            # cancellation and leave the prover running.
            _kill_process_tree(victim)
        for path in ((problem_path if own_problem else None), out_path, proof_path):
            if path is None:
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
