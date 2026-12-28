"""Explicit one-time optional Windows Qwen launcher. Never run by default."""
from __future__ import annotations
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import sys

from property_record_agent import (
    ChoiceOnlyOllamaPlanner, LocalOllamaPlanner, ChoiceFailure,
    run_agent, validate_request, report_exit,
)


class LockUnavailable(Exception):
    """Safe category, not operating-system paths or error strings."""


class ExistingWindowsLease:
    """Cooperate with the verified shared one-byte msvcrt lock.

    This code must receive the exact existing owner-approved path. It never
    creates a lock file or writes data, and performs no retry.
    """
    def __init__(self, path: str):
        self.path = path
        self.held = False

    @contextmanager
    def hold(self):
        if os.name != "nt":
            raise LockUnavailable("windows_lock_unavailable")
        import msvcrt
        path = Path(self.path)
        if not path.is_absolute() or tuple(part.casefold() for part in path.parts[-3:]) != (
            "chatgpt-tasks", "outbox", "local-inference.lock"
        ):
            raise LockUnavailable("existing_lock_path_invalid")
        try:
            if path.is_symlink() or not path.is_file():
                raise LockUnavailable("existing_lock_missing_or_link")
            # Reject reparse points in this path rather than following them.
            for part in (path, *path.parents):
                if part.is_symlink():
                    raise LockUnavailable("existing_lock_link")
                info = part.lstat()
                if getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
                    raise LockUnavailable("existing_lock_reparse_point")
            handle = path.open("r+b", buffering=0)
        except OSError:
            raise LockUnavailable("existing_lock_open_failed")
        acquired = False
        try:
            if os.fstat(handle.fileno()).st_size < 1:
                raise LockUnavailable("existing_lock_empty")
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise LockUnavailable("shared_lock_busy_or_unavailable")
            acquired = True
            self.held = True
            yield
        finally:
            self.held = False
            try:
                if acquired:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            finally:
                handle.close()

    @contextmanager
    def assert_held(self):
        """Do not reacquire; the outer lease spans the complete agent run."""
        if not self.held:
            raise ChoiceFailure("shared_lock_not_held")
        yield


def _failure(reason: str, verdict: str = "MISSING", model_calls: int = 0):
    return {"goal": "record", "planner": "local_ollama_choice_only",
            "verdict": verdict, "complete": False, "reason": reason,
            "modelCalls": model_calls, "observations": [], "journal": []}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="One-time Windows local Qwen evidence-choice run; explicit owner consent required")
    p.add_argument("--postcode", required=True)
    p.add_argument("--claimed-district", required=True)
    p.add_argument("--model", required=True, choices=sorted(LocalOllamaPlanner.MODELS))
    p.add_argument("--existing-lock", required=True, help="Exact verified existing KUBERA shared-lock path")
    p.add_argument("--owner-consent", action="store_true", help="Only set after separate current owner approval")
    args = p.parse_args(argv)
    _, _, invalid = validate_request(args.postcode, "record", args.claimed_district)
    if invalid:
        result = _failure(invalid, "invalid_input")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 2
    if not args.owner_consent:
        result = _failure("explicit_owner_consent_required")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 3
    lease = ExistingWindowsLease(args.existing_lock)
    planner = None
    try:
        with lease.hold():
            planner = ChoiceOnlyOllamaPlanner(
                model=args.model, owner_consent=True, shared_lock_lease=lease.assert_held,
                timeout_seconds=120,
            )
            result = run_agent(args.postcode, "record", claimed_district=args.claimed_district,
                               planner=planner, max_steps=4, deadline_seconds=150)
    except (LockUnavailable, OSError, ValueError) as exc:
        # Do not claim success or retry if lock acquisition/release/integration failed.
        reason = str(exc) if isinstance(exc, LockUnavailable) else "lock_or_launcher_failed"
        result = _failure(reason, model_calls=planner.model_calls if planner else 0)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return report_exit(result)


if __name__ == "__main__":
    sys.exit(main())
