"""Run the door decision flow with simulated inputs and outputs."""

import argparse
import json
from dataclasses import asdict, dataclass
from typing import Literal


FaceResult = Literal["owner", "visitor", "unknown", "capture_error"]
APPROVAL_TIMEOUT_SECONDS = 300


@dataclass(frozen=True)
class Action:
    event_id: str
    kind: str
    detail: str = ""


class DoorFlow:
    """Call from one event loop and supply times from a monotonic clock."""

    def __init__(self) -> None:
        self.pending_deadlines: dict[str, float] = {}

    def on_knock(self, event_id: str, face: FaceResult, now: float) -> list[Action]:
        actions = self.expire(now)
        if event_id in self.pending_deadlines:
            return actions + [Action(event_id, "knock_ignored", "already_pending")]

        actions.append(Action(event_id, "recognition_result", face))
        if face == "owner":
            return actions + self._allow(event_id, "owner")
        if face == "visitor":
            self.pending_deadlines[event_id] = now + APPROVAL_TIMEOUT_SECONDS
            return actions + [
                Action(event_id, "lcd", "VISITOR WAITING"),
                Action(event_id, "request_approval"),
            ]

        message = "CAPTURE FAILED" if face == "capture_error" else "PLEASE RETRY"
        return actions + [Action(event_id, "lcd", message)]

    def on_decision(self, event_id: str, decision: str, now: float) -> list[Action]:
        actions = self.expire(now)
        if event_id not in self.pending_deadlines:
            return actions + [Action(event_id, "decision_ignored", "no_matching_visit")]
        if decision not in ("approve", "reject"):
            return actions + [Action(event_id, "decision_ignored", "invalid_decision")]

        del self.pending_deadlines[event_id]
        if decision == "approve":
            return actions + self._allow(event_id, "visitor_approved")
        return actions + [Action(event_id, "visitor_rejected"), Action(event_id, "lcd", "NICE TRY")]

    def expire(self, now: float) -> list[Action]:
        actions = []
        for event_id, deadline in list(self.pending_deadlines.items()):
            if now >= deadline:
                del self.pending_deadlines[event_id]
                actions.extend([
                    Action(event_id, "visitor_timed_out"),
                    Action(event_id, "lcd", "NICE TRY"),
                ])
        return actions

    @staticmethod
    def _allow(event_id: str, reason: str) -> list[Action]:
        return [
            Action(event_id, "access_granted", reason),
            Action(event_id, "lcd", "ACCESS GRANTED"),
            Action(event_id, "cycle_latch"),
        ]


def print_actions(scenario: str, time_seconds: int, actions: list[Action]) -> None:
    for action in actions:
        print(json.dumps({
            "scenario": scenario,
            "simulated_seconds": time_seconds,
            **asdict(action),
        }))


def run_scenario(name: str) -> None:
    flow = DoorFlow()
    initial_face: FaceResult = "visitor"
    if name == "owner":
        initial_face = "owner"
    elif name == "unknown":
        initial_face = "unknown"
    elif name == "capture-error":
        initial_face = "capture_error"

    event_id = f"demo-{name}"
    print_actions(name, 0, flow.on_knock(event_id, initial_face, now=0))
    if name == "approve":
        print_actions(name, 10, flow.on_decision("other-event", "approve", now=10))
        print_actions(name, 20, flow.on_decision(event_id, "approve", now=20))
        print_actions(name, 21, flow.on_decision(event_id, "approve", now=21))
    elif name == "reject":
        print_actions(name, 20, flow.on_decision(event_id, "reject", now=20))
    elif name == "timeout":
        print_actions(name, 300, flow.expire(now=300))
        print_actions(name, 301, flow.on_decision(event_id, "approve", now=301))


def main() -> None:
    scenarios = ("owner", "approve", "reject", "timeout", "unknown", "capture-error")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=("all", *scenarios), default="all")
    selected = parser.parse_args().scenario
    selected_scenarios = scenarios if selected == "all" else (selected,)
    for name in selected_scenarios:
        run_scenario(name)


if __name__ == "__main__":
    main()
