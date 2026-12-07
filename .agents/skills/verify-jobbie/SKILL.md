---
name: verify-jobbie
description: Verify Jobbie's local CLI journeys using temporary state before reviewing a change.
---

Install `requirements-dev.txt` in the active Python environment. Run `./scripts/verify` from the repository. A successful run prints a JSON object with `ok: true` and each command's exit code. It uses a fresh temporary directory and deletes that directory when done. Preserve stdout as the proof artifact.

The feature map is `.verification/feature-map.json`. The harness uses synthetic jobs and never invokes `run`, because dry runs can contact sources and persist provider safety state. It verifies local configuration, review search, health, catalogue, and isolated owner search, feedback, skip, research and application argument checks. Live application preparation remains unverified. It does not establish deployed behavior or real provider delivery.
