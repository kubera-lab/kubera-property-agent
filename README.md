# KUBERA Property Agent

A small read-only agent that checks a property record against official open data. You give it a UK postcode and the district written in the record. It looks up the real district, compares the two, checks the river and sea flood map for England, and returns one JSON report with every source, time and step.

![How the agent decides its steps](docs/screenshots/property-agent-flow.svg)

Python standard library only. No API keys, no paid services, nothing to install.

## Status

| Part | Status on 28 December 2026 |
| :--- | :--- |
| Rules mode (no AI model) | Verified: real runs against the live public sources, see [TEST_EVIDENCE.md](TEST_EVIDENCE.md) |
| Unit tests | 45 tests on Windows: 44 pass, 1 skipped because it applies only outside Windows |
| Local AI model mode (Qwen through Ollama) | Verified once: two real runs with qwen2.5:3b on 28 December 2026 (choice run `consistent`, negative run `invalid_input`), see [TEST_EVIDENCE.md](TEST_EVIDENCE.md). Reliability over many runs is not yet measured |

This is a prototype, version 0.2, not a hosted service.

## Run it

Requires Python 3 (checked on 3.12) and an internet connection.

```sh
python property_record_agent.py --goal record --postcode "CR4 4NN" --claimed-district Merton
python property_record_agent.py --goal location --postcode "CR4 4NN"
python property_record_agent.py --goal flood --postcode "CR4 4NN"
python -m unittest -v
```

The tests use no network and no model.

## What the answer means

| Verdict | Meaning |
| :--- | :--- |
| `consistent` | The district in the record matches the official one. |
| `suspicious` | The names differ. This is a reason to look again, not proof of fraud. |
| `checked` | The `location` or `flood` goal got complete answers from its sources. |
| `invalid_input` | The input was rejected for the `record` goal. No request was sent. |
| `out_of_scope` | The sources do not cover this place, for example flood data outside England. |
| `MISSING` | A source failed or gave an incomplete answer. The agent says so instead of guessing. |

Exit code 0 means the evidence is complete, 2 means invalid or out of scope, 3 means incomplete.

## How it decides

After an English postcode is confirmed, two checks are allowed: compare the district, or query the flood map. The planner picks the order, and both must finish before a verdict. Every choice passes a guard that rejects unknown tools, repeats, skipped steps, early finishes and malformed answers. Details are in [ARCHITECTURE.md](ARCHITECTURE.md).

- **Rules planner (default):** fixed priority, no AI.
- **Local model planner (optional):** a local Qwen model may choose only the order of those two checks. It never sees the postcode or district, and cannot change facts, web addresses or the verdict.

`launch_local_model.py` is written for the author's Windows computer. It needs an existing shared lock file, so that two programs do not use the model at once, and an explicit consent flag. It will not start elsewhere without changes.

## Limits

- A postcode is represented by its centre point, not by a building.
- The flood check covers current river and sea planning zones and ignores defences. An empty result does not mean that a property is safe.
- No ownership, valuation, energy certificate, insurance, legal or buying conclusion.
- Use test data only. The claimed district is compared locally and is not sent anywhere; the postcode is sent to Postcodes.io, and its centre point to the Environment Agency.

## Sources and licences

- [Postcodes.io](https://postcodes.io/docs/postcode/lookup/), Great Britain postcode data under [OS OpenData terms](https://postcodes.io/docs/licences/). Northern Ireland is excluded.
- [Environment Agency Flood Map for Planning](https://www.data.gov.uk/dataset/104434b0-5263-4c90-9b1e-e43b1d57c750/flood-map-for-planning-flood-zones1), [Open Government Licence v3.0](https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/).

Each report carries the attribution its sources require. AI tools helped to write the code. Code: [MIT](LICENSE), Nikola Kubera. The data keeps its providers' licences.
