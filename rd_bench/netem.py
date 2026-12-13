"""Safe Linux tc netem network impairment wrapper with strict handle ownership & cleanup."""

from __future__ import annotations

import contextlib
import re
import shlex
import signal
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

NETEM_HANDLE = "7b7b:"
# Only unconfigured kernel default root qdiscs (handle 0:) may be replaced safely
SAFE_DEFAULT_QDISCS = {"noqueue", "pfifo_fast", "fq_codel"}


@dataclass(frozen=True)
class NetemProfile:
    name: str
    description: str
    tc_args: str  # empty string means clean (no qdisc)


PROFILES: dict[str, NetemProfile] = {
    "clean": NetemProfile("clean", "Unimpaired baseline link", ""),
    "loss_3pct_80ms": NetemProfile(
        "loss_3pct_80ms",
        "3% packet loss + 80 ms egress delay",
        "delay 80ms 5ms distribution normal loss 3%",
    ),
    "wan_150ms_1pct": NetemProfile(
        "wan_150ms_1pct",
        "150 ms RTT + 1% loss (intercontinental WAN)",
        "delay 150ms 10ms distribution normal loss 1%",
    ),
    "bw_4mbps": NetemProfile(
        "bw_4mbps",
        "4 Mbit/s bandwidth cap + 20 ms delay",
        "delay 20ms rate 4mbit",
    ),
}


def _run_cmd(cmd: str, ssh_host: Optional[str] = None, check: bool = True) -> subprocess.CompletedProcess:
    if ssh_host:
        full = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", ssh_host, cmd]
    else:
        full = ["sh", "-c", cmd]
    return subprocess.run(full, capture_output=True, text=True, check=check)


def _inspect_root_qdisc(iface: str, ssh_host: Optional[str] = None) -> tuple[Optional[str], Optional[str]]:
    """Return `(qdisc_kind, handle)` for the interface root qdisc. Raises on tc/SSH failure."""
    q_iface = shlex.quote(iface)
    res = _run_cmd(f"tc qdisc show dev {q_iface}", ssh_host=ssh_host, check=True)
    for line in res.stdout.splitlines():
        if " root " not in line:
            continue
        m = re.match(r"qdisc\s+(\S+)\s+(\S+)\s+root\b", line.strip())
        if m:
            return m.group(1), m.group(2)
    return None, None


def clear_netem(iface: str, ssh_host: Optional[str] = None) -> bool:
    """Remove ONLY the rd-bench owned netem qdisc (handle 7b7b:). Propagates failures."""
    kind, handle = _inspect_root_qdisc(iface, ssh_host=ssh_host)
    if kind == "netem" and handle == NETEM_HANDLE:
        q_iface = shlex.quote(iface)
        _run_cmd(f"tc qdisc del dev {q_iface} root handle {NETEM_HANDLE}", ssh_host=ssh_host, check=True)
        return True
    return False


def apply_netem(iface: str, profile_name: str, ssh_host: Optional[str] = None) -> None:
    if profile_name not in PROFILES:
        raise ValueError(f"Unknown netem profile: {profile_name} (valid: {', '.join(PROFILES)})")
    clear_netem(iface, ssh_host=ssh_host)
    prof = PROFILES[profile_name]
    if not prof.tc_args:
        return

    kind, handle = _inspect_root_qdisc(iface, ssh_host=ssh_host)
    is_unconfigured_default = kind is None or (kind in SAFE_DEFAULT_QDISCS and handle == "0:")
    if not is_unconfigured_default:
        raise RuntimeError(
            f"Refusing to overwrite configured root qdisc '{kind} {handle}' on {iface}. Clear it manually first."
        )

    q_iface = shlex.quote(iface)
    _run_cmd(
        f"tc qdisc replace dev {q_iface} root handle {NETEM_HANDLE} netem {prof.tc_args}",
        ssh_host=ssh_host,
        check=True,
    )


def _lock_path(iface: str, ssh_host: Optional[str] = None) -> Path:
    host_tag = re.sub(r"[^A-Za-z0-9_.-]+", "_", ssh_host or "local")
    iface_tag = re.sub(r"[^A-Za-z0-9_.-]+", "_", iface)
    return Path(tempfile.gettempdir()) / f"rd-bench-netem-{host_tag}-{iface_tag}.lock"


@contextlib.contextmanager
def _interface_lock(iface: str, ssh_host: Optional[str] = None) -> Iterator[Path]:
    try:
        import fcntl
    except ImportError:
        fcntl = None  # type: ignore[assignment]
    lock_file = _lock_path(iface, ssh_host=ssh_host)
    if fcntl is None:
        yield lock_file
        return
    fh = open(lock_file, "a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            target = f"{ssh_host}:{iface}" if ssh_host else iface
            raise RuntimeError(
                f"Another rd-bench netem session is already active on {target} (lock: {lock_file})"
            ) from exc
        yield lock_file
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


@contextlib.contextmanager
def netem_guard(iface: str, profile_name: str, ssh_host: Optional[str] = None) -> Iterator[NetemProfile]:
    """Apply netem for the duration of a test and guarantee cleanup even on SIGINT/SIGTERM."""
    if profile_name not in PROFILES:
        raise ValueError(f"Unknown netem profile: {profile_name} (valid: {', '.join(PROFILES)})")
    prof = PROFILES[profile_name]
    with _interface_lock(iface, ssh_host=ssh_host):
        prev_int = signal.getsignal(signal.SIGINT)
        prev_term = signal.getsignal(signal.SIGTERM)

        def _cleanup_handler(signum, _frame):
            clear_netem(iface, ssh_host=ssh_host)
            raise SystemExit(128 + signum)

        signal.signal(signal.SIGINT, _cleanup_handler)
        signal.signal(signal.SIGTERM, _cleanup_handler)
        try:
            apply_netem(iface, profile_name, ssh_host=ssh_host)
            yield prof
        finally:
            clear_netem(iface, ssh_host=ssh_host)
            signal.signal(signal.SIGINT, prev_int)
            signal.signal(signal.SIGTERM, prev_term)
