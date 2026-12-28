# Test evidence

Run on 28 December 2026 on a Windows computer, Python 3.12.10, with the code in this repository.

## Unit tests

`python -B -m unittest -v`: 45 tests, 44 passed, 1 skipped (`test_launcher_non_windows_fails_closed`, which applies only outside Windows). The tests use simulated sources and a simulated model.

## Real runs in rules mode

These runs called the live public sources. No AI model was used.

| Input | Verdict | Exit code | Requests |
| :--- | :--- | :--- | :--- |
| CR4 4NN, claimed district Merton | `consistent` | 0 | 2, both HTTP 200 |
| CR4 4NN, claimed district Croydon (deliberately wrong) | `suspicious` | 0 | 2, both HTTP 200 |
| INVALID, claimed district Merton | `invalid_input` | 2 | 0 |

First run, with the JSON report shortened:

```json
{
  "goal": "record",
  "planner": "deterministic_rules",
  "verdict": "consistent",
  "complete": true,
  "journal": [
    { "step": 1, "action": "postcode_lookup", "outcome": "checked" },
    { "step": 2, "action": "record_check", "outcome": "checked", "allowedBefore": ["record_check", "flood_lookup"] },
    { "step": 3, "action": "flood_lookup", "outcome": "checked" },
    { "step": 4, "action": "finish", "outcome": "consistent" }
  ],
  "reason": "both_record_and_flood_evidence_checked"
}
```

Sources were retrieved at 13:48:06 UTC. The official district was Merton. No mapped flood zone 2 or 3 was returned at the postcode centre point, which is not a finding that any property is safe.

## Not done yet

A run with a real local model is **PENDING**. Nothing here shows how a real model behaves in this agent.
