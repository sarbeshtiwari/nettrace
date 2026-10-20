# Cell Availability Degradation

Applies when a cell reports reduced or zero availability.

## Symptoms
- `availability_pct` below threshold.
- `cell_availability_degraded` or `cell_out_of_service`.

## Checks
1. Determine whether sibling cells at the same site are also affected.
   - Only this cell: suspect a cell-level cause such as a carrier lock.
   - All cells at the site: suspect site power or the parent transport link.
2. Check configuration changes on the cell and on its parent site.
3. Walk the dependency chain upwards and check each ancestor for alarms.

## Cautions
- Zero availability with zero traffic is an outage. High utilisation with normal
  availability is capacity. Do not confuse them.

## Remediation
Depends on the cause established above.
