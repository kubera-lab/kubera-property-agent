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

## Real local model run

Run on 28 December 2026, 18:00 UTC, on the author's Windows Mini-PC. The model was **qwen2.5:3b** through Ollama on 127.0.0.1, with the existing shared lock and the owner's consent flag. There were exactly two runs, and the scenario was written down before they started.

| Run | Input | Verdict | Exit code | Model calls | Time |
| :--- | :--- | :--- | :--- | :--- | :--- |
| A, choice | CR4 4NN, claimed district Merton | `consistent` | 0 | 1 | 10 s |
| B, negative | XXX, claimed district Merton | `invalid_input` | 2 | 0 | under 1 s |

In run A, after the postcode was checked, the rules allowed both `record_check` and `flood_lookup`. The model chose `record_check` and returned a valid choice in the required format. The remaining step was then fixed by the rules. Journal of run A, without the model's text:

```json
[
  { "step": 1, "action": "postcode_lookup", "outcome": "checked", "allowedBefore": ["postcode_lookup"], "selectedBy": "policy" },
  { "step": 2, "action": "record_check", "outcome": "checked", "allowedBefore": ["record_check", "flood_lookup"], "selectedBy": "local_model" },
  { "step": 3, "action": "flood_lookup", "outcome": "checked", "allowedBefore": ["flood_lookup"], "selectedBy": "policy" },
  { "step": 4, "action": "finish", "outcome": "consistent", "allowedBefore": ["finish"], "selectedBy": "policy" }
]
```

Both source requests returned HTTP 200: postcodes.io response SHA-256 `f2e293be…6e1f`, Environment Agency response SHA-256 `f3f40c37…6105`. In run B the input was rejected before any network or model call. After the runs, Ollama reported no model loaded (`/api/ps` → `{"models":[]}`).

What this shows: a small local model can make the one choice this agent offers it, inside the guard. What it does not show: how the model behaves on other inputs, or how reliable it is over many runs. That needs more runs.
