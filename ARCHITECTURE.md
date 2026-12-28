# v0.2 adaptive agent

```text
goal + postcode + (record only: synthetic claimed district)
 -> strict input validator
 -> planner + policy guard
 -> lookup postcode, retain selected source facts/provenance
 -> nonforced choice for valid England postcode + record goal:
       record_check     OR     flood_lookup
 -> observe result and complete the independent remaining action
 -> finish only when both required observations exist
 -> synthetic name consistency verdict + separate centroid flood evidence
```

| State | Legal choices |
| --- | --- |
| No verified postcode | postcode_lookup |
| Location goal and postcode terminal | finish |
| Flood goal and England postcode checked | flood_lookup |
| Record goal, England location checked, neither check attempted | record_check **or** flood_lookup |
| Record goal after only record_check | flood_lookup |
| Record goal after only flood_lookup | record_check |
| Record goal after both observations | finish |
| Record goal outside England but checked GB location | record_check then finish MISSING for flood scope |
| Source lookup missing or out of scope | finish MISSING/out_of_scope as appropriate |

For record, if one independent action fails, the other remains legal; overall verdict stays MISSING. Record comparison is deterministic and evidence-linked, and does not create a fraud finding. Flood result is not used to infer property-level safety or the district comparison.

## Guard and evidence

- Tool JSON exactly a single field tool, known action, no arguments. No arbitrary URL, command, execution or file tool.
- Guard rejects duplicate actions, invalid order, early finish, exhausted budget, malformed model output and unexpected tool failure.
- Rules baseline: chooses one of allowedNext, with fixed priority. Choice-only model adapter: if exactly one action is legal, policy chooses it; if two are legal, request one structured choice from explicitly approved Qwen over localhost. No model text is persisted. Model can choose either order but cannot change facts, bypass observation/finish guards or invent tool arguments.
- Max 4 decision steps for record, 3 for existing goals; at most 2 public requests and one local model request for optional choice-only route. Public response cap 8 MiB, socket timeout at most 12 sec, checked deadlines; optional model timeout at most 120 sec and global cooperative deadline 150 sec. A blocked socket read can overrun until socket timeout; no hard real-time guarantee.
- Sources include exact URL, retrieval time, HTTP status, byte hash, licence and attribution. record_check is derived from postcode_lookup and inherits source response hash in journal; no raw payload is retained. The synthetic claim is local-only; model receives only statuses, legal actions, goal and remaining steps.
- No public webhook, service, API key, model downloads, arbitrary commands, automatic retry or scheduling.

## Windows model launcher

Separate explicit command after actual owner consent. It uses verified shared lock interface: existing file only, one first-byte `msvcrt.LK_NBLCK` attempt, no file creation/writes, no retry. Hold across complete agent run; planner checks lease already held, does not acquire another lock. Finally unlock same byte and close. Symlink/reparse/empty path rejected, non-Windows fails closed. Actual exact path supplied by host; do not invent or bypass lock. Actual lock acquisition and live Qwen selection pending owner consent. The model is optional and never started by unit tests or rules CLI.
