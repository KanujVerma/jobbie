# Documentation and delivery

`SPEC.md` is the current product specification and `AGENTS.md` contains the current development rules. Historical phase documents, handoffs, and release logs provide context, not proof of current behavior or additional release gates. Inspect the code, current GitHub state, and external service state when needed.

Update documentation when a change makes it inaccurate or when a durable decision or operational procedure needs to be recorded. Do not require three handoff edits on every functional change. The existing `scripts/check_handoff_docs.py` and its tests are historical; `.github/workflows/test.yml` does not invoke the script.

Run relevant local checks as the primary verification gate. Run applicable CI asynchronously for the exact revision and report its actual status; pending or failed remote CI does not replace local verification or automatically block a merge. Record meaningful results, risks, and remaining blockers in the pull request. Preserve delivery history, privacy, and existing runtime safeguards during migration. A synthetic test does not establish live deployment or production behavior.

Resolve major review findings before merging; never merge unresolved P0 privacy, consent, or data-loss issues. Respect applicable repository protections and required approvals.
