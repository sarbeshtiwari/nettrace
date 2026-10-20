# Capacity Overload

Applies when demand exceeds what a cell can serve. **Nothing is broken.**

## Symptoms
- PRB utilisation sustained above 90%.
- Active users still climbing.
- Throughput flat: it has stopped tracking demand.
- User-plane latency rising.
- Availability **normal**.

## Checks
1. Confirm utilisation is above threshold for several consecutive samples, not one spike.
2. Compare active users against throughput. Users rising while throughput flattens is
   saturation.
3. Confirm availability stayed healthy. A loaded cell is still a working cell.
4. Confirm there is **no** configuration change and **no** hardware or power alarm on the
   cell or its site.
5. Check whether a neighbouring site failed, which would make this displaced traffic rather
   than organic growth.

## Cautions
- Absence of a fault is the finding. Do not escalate to hardware replacement.
- Congestion caused by a neighbour outage is a different incident with a different root
  cause.

## Remediation
Capacity action: carrier addition, load balancing, or scheduler retuning.
