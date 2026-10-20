# Carrier Configuration Failure

Applies when a cell stops serving traffic shortly after a configuration deployment.

## Symptoms
- Cell availability drops to zero while sibling cells on the same site stay up.
- Site availability falls by roughly the share of carriers affected.
- `ran.cell_manager` logs an administrative state transition.

## Checks
1. List configuration changes on the parent **site** within 30 minutes before the outage.
2. Look for `carrier_*_admin_state` moving from `unlocked` to `locked`.
3. Confirm the change timestamp precedes the first cell alarm.
4. Check whether sibling cells absorbed the traffic. Utilisation rising there supports a
   configuration cause rather than a hardware fault.

## Cautions
- The root entity is the **site** the change was pushed to, not the cell that alarmed.
- A configuration change close in time is not sufficient on its own. Verify the changed
  parameter actually governs the failed cell.

## Remediation
Revert the carrier admin state and confirm the cell resumes broadcasting.
