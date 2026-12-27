"""Local command verification runner for post-step validation."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess
import time


@dataclass
class VerificationResult:
    passed: bool
    exit_code: int
    command: str
    cwd: str
    duration_sec: float
    stdout_tail: str = ""
    stderr_tail: str = ""
    timed_out: bool = False

    def error_excerpt(self, max_chars: int = 2000) -> str:
        combined = "\n".join(part for part in (self.stderr_tail, self.stdout_tail) if part).strip()
        if not combined:
            if self.timed_out:
                return f"Verification command timed out after {self.duration_sec:.1f}s."
            return f"Verification command exited with code {self.exit_code} and no output."
        if len(combined) > max_chars:
            return "...(truncated)\n" + combined[-max_chars:]
        return combined


def run_verification(
    command: str,
    *,
    cwd: str | Path | None = None,
    timeout_sec: float = 300.0,
) -> VerificationResult:
    """Execute a local verification shell command and capture bounded output."""
    work_dir = str(Path(cwd).expanduser().resolve()) if cwd else str(Path.cwd())
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=work_dir,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            timeout=timeout_sec,
        )
        return VerificationResult(
            passed=proc.returncode == 0,
            exit_code=proc.returncode,
            command=command,
            cwd=work_dir,
            duration_sec=time.monotonic() - t0,
            stdout_tail=(proc.stdout or "")[-4000:].strip(),
            stderr_tail=(proc.stderr or "")[-4000:].strip(),
            timed_out=False,
        )
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return VerificationResult(
            passed=False,
            exit_code=124,
            command=command,
            cwd=work_dir,
            duration_sec=time.monotonic() - t0,
            stdout_tail=out[-4000:].strip(),
            stderr_tail=err[-4000:].strip(),
            timed_out=True,
        )
