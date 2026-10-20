# Site Power Failure

Applies when every cell at a site stops together.

## Symptoms
- `mains_power_failure`, and often `battery_backup_unavailable`.
- Site and all its cells report zero availability simultaneously.
- `site.power` logs rectifier input voltage out of range.
- Neighbouring sites show rising load as traffic reselects.

## Checks
1. Confirm all cells at the site failed within the same minute: a shared-cause signature.
2. Check the power alarms and `site.power` logs.
3. Read `power_backup` for the site from the topology.
4. Verify the parent transport link is healthy. If it is, the fault is local to the site.

## Cautions
- Neighbour congestion is a **consequence**, not a second incident. Do not open a capacity
  investigation for it.
- Several cells failing together can also mean a transport or core fault. Use the
  dependency chain to tell them apart.

## Remediation
Dispatch a field engineer for mains supply and battery string replacement.
