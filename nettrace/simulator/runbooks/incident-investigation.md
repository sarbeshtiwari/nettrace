# General Incident Investigation

The default procedure when no specific runbook applies.

## Steps
1. **Scope.** Identify the triggering alarm and the entities depending on its entity.
2. **Collect.** Gather alarms, logs, KPIs and configuration changes for those entities
   across the window.
3. **Correlate.** Align timestamps. Establish what happened first.
4. **Hypothesise.** Propose causes that explain *all* the symptoms, not merely the loudest.
5. **Falsify.** Actively look for evidence contradicting each hypothesis.
6. **Check completeness.** Record missing or gapped data before assigning confidence.
7. **Conclude.** State the root cause, the evidence supporting it, the evidence against it,
   and what remains unknown.

## Cautions
- Temporal proximity is not causation. Expect at least one innocent change near the fault.
- If the evidence does not support any cause strongly, the correct conclusion is
  **no actionable root cause**. Reporting a weak cause as a conclusion is worse than
  reporting uncertainty.
- Prefer the explanation requiring the fewest independent faults.
