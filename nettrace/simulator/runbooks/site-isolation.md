# Site Isolation

Applies when a site is unreachable from the management plane.

## Symptoms
- `site_unavailable`.
- No KPI samples, or zero values, for the site and its cells.
- Management agent shutdown messages in logs.

## Checks
1. Separate power loss from transport loss. A power failure shows `site.power` errors,
   whereas transport loss leaves the site powered but unreachable.
2. Check the parent link for `link_down`.
3. Check whether the other site on the same link is also isolated. If so, the link is the
   likely cause.

## Cautions
- Missing KPI samples can also mean a collector gap rather than an outage. Confirm against
  alarms before concluding the site is down.

## Remediation
Transport fault or field dispatch, depending on which cause is established.
