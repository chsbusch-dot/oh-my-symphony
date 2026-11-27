"""Single owner of the orchestrator's live dispatch/slot state.

Initiative A of docs/improvements/architecture-improvement-plan-2026-07-05.md
(Encapsulate Record + Tell, Don't Ask). The rules that used to be scattered
across dispatch/completion/retry/reconcile call sites are encoded once here:

- **Slot budget counts owned backoff, not contention waits.** A ticket holds
  its slot through ordinary retry/continuation backoff, while dependency and
  capacity waits stay in-flight without blocking work that can make progress.
- **Task identity before eviction.** A worker-done callback may fire after
  the 1s retry timer installed a *fresh* entry under the same key; only the
  entry whose `worker_task` is the finished task may be treated as stale.
- **One pending retry per issue.** Installing a retry cancels the previous
  timer so a ticket can never hold two timers.

The tick loop is the de-facto single writer of this state; keeping every
mutation behind these methods makes that explicit.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from .entries import RetryEntry, RunningEntry


@dataclass
class BudgetGuard:
    """Tracker state a turn-budget flag is pinned to.

    A budget flag holds while the card stays where the budget stop left it.
    Once an operator moves the card (`board mv`, the web API, the tracker's
    own UI) the tick sees a different state and releases the flag.

    - ``state``: normalized tracker state the card settled in, or None until
      the first trustworthy read (rehydrated flags start here).
    - ``armed_epoch``: reads that began before the flag was (re)armed are
      stale; they may still show the pre-stop state.
    - ``parking``: True while the budget handler is moving the card to its
      parking state, so the handler's own transition never counts as an
      operator move.
    - ``in_candidates``: the last read came from the active candidate list.
      A card that then drops out of the list is re-read once by id.
    """

    state: str | None = None
    armed_epoch: int = 0
    parking: bool = False
    in_candidates: bool = False


class DispatchState:
    """Owns live slot state; its methods are the intended mutation surface.

    ``Orchestrator`` still exposes the collections read-only for the many
    legacy read sites (and tests); new code should go through the mutators.
    """

    def __init__(self) -> None:
        self.running: dict[str, RunningEntry] = {}
        self.claimed: set[str] = set()
        self.retry: dict[str, RetryEntry] = {}
        self.persisted_retry_attempts: dict[str, int] = {}
        self.turn_budget_exhausted: set[str] = set()
        self.turn_budget_guards: dict[str, BudgetGuard] = {}
        self._budget_epoch = 0

    # ------------------------------------------------------------------
    # slot budget
    # ------------------------------------------------------------------

    def available_slots(self, max_concurrent_agents: int) -> int:
        """Slots left after running and explicitly slot-holding retries.

        Ordinary backoff holds ownership through the Todo -> Done lifecycle.
        Classified dependency/capacity waits remain in ``retry`` for duplicate
        prevention, but set ``holds_slot=False`` so their blocker can run.
        """
        held_retries = sum(entry.holds_slot for entry in self.retry.values())
        in_flight = len(self.running) + held_retries
        return max(max_concurrent_agents - in_flight, 0)

    def in_flight_ids(self) -> set[str]:
        return set(self.running) | set(self.retry)

    # ------------------------------------------------------------------
    # run lifecycle
    # ------------------------------------------------------------------

    def begin_run(self, issue_id: str, entry: RunningEntry) -> None:
        """Register a dispatched worker and mark the issue claimed."""
        self.running[issue_id] = entry
        self.claimed.add(issue_id)

    def abort_run(self, issue_id: str) -> RunningEntry | None:
        """Roll back `begin_run` when task creation fails."""
        self.claimed.discard(issue_id)
        return self.running.pop(issue_id, None)

    def entry_owned_by(
        self, issue_id: str, task: asyncio.Task[None]
    ) -> RunningEntry | None:
        """Return the running entry only if it belongs to `task`.

        The done-callback identity invariant: `_on_worker_exit` yields once,
        and the continuation retry timer can install a fresh entry under the
        same key inside that yield. A stale callback acting on the fresh
        entry would eject a live worker (slot leak + sibling double-start).
        """
        entry = self.running.get(issue_id)
        if entry is None or entry.worker_task is not task:
            return None
        return entry

    def entry_foreign_to(self, issue_id: str, task: asyncio.Task[None]) -> bool:
        """True when a running entry exists under `issue_id` but isn't `task`'s.

        Distinct from `entry_owned_by`, which also returns "not owned" when
        there is no entry at all — that ambiguity is fine for the
        done-callback (nothing to clean up either way), but the worker exit
        path (AF-01) must tell "no entry" (legitimate no-op) apart from
        "wrong owner" (a stale zombie whose exit must not touch the fresh
        entry that replaced it).

        `entry.worker_task is None` is treated as owned (not foreign): many
        callers — tests and other internal call sites — drive
        `_run_agent_attempt`/`_on_worker_exit_impl` directly against a
        hand-installed entry that never went through `_dispatch`, so its
        `worker_task` is never set. Only a *populated* `worker_task` that
        disagrees with `task` is a genuine identity conflict.
        """
        entry = self.running.get(issue_id)
        return (
            entry is not None
            and entry.worker_task is not None
            and entry.worker_task is not task
        )

    def prune_claims_not_in(self, keep: set[str]) -> set[str]:
        """G1 — drop claims with no in-flight owner; returns the pruned ids.

        A claim without a running worker, pending retry, terminal persist,
        or escalation is a leak from an interrupted dispatch; left alone it
        blocks the ticket from ever dispatching again.
        """
        stale = self.claimed - keep
        self.claimed -= stale
        return stale

    # ------------------------------------------------------------------
    # turn-budget guards
    # ------------------------------------------------------------------

    def budget_epoch(self) -> int:
        """Snapshot to take before a tracker read that judges budget flags."""
        return self._budget_epoch

    def arm_budget_guard(self, issue_id: str, state: str | None = None) -> None:
        """(Re)pin the flag for `issue_id`; reads begun before now go stale."""
        self._budget_epoch += 1
        self.turn_budget_guards[issue_id] = BudgetGuard(
            state=state, armed_epoch=self._budget_epoch
        )

    def begin_budget_park(self, issue_id: str) -> None:
        """Hold off release judgments while the card moves to its parking state."""
        if issue_id in self.turn_budget_exhausted:
            self.turn_budget_guards.setdefault(issue_id, BudgetGuard()).parking = True

    def end_budget_park(self, issue_id: str, parked_state: str | None) -> None:
        """Re-arm against the parking state (None: learn it from the next read)."""
        if issue_id in self.turn_budget_exhausted:
            self.arm_budget_guard(issue_id, parked_state)

    def release_budget_guard(self, issue_id: str) -> None:
        """Forget the in-memory flag once its persisted row is cleared."""
        self.turn_budget_exhausted.discard(issue_id)
        self.turn_budget_guards.pop(issue_id, None)

    # ------------------------------------------------------------------
    # retry timers
    # ------------------------------------------------------------------

    def cancel_pending_retry(self, issue_id: str) -> RetryEntry | None:
        """Pop the pending retry (if any) and cancel its timer."""
        existing = self.retry.pop(issue_id, None)
        if existing is not None:
            existing.timer_handle.cancel()
        return existing

    def schedule_retry(self, issue_id: str, entry: RetryEntry) -> None:
        """Install `entry` as the one pending retry for `issue_id`.

        Cancels any previously pending timer first so an issue can never
        hold two live retry timers.
        """
        self.cancel_pending_retry(issue_id)
        self.retry[issue_id] = entry
