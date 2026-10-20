# KPI Baselining

How to decide whether a KPI value is abnormal.

## Steps
1. Compare against the same series before the incident, not against a fixed number.
2. Account for the daily traffic curve. Utilisation of 65% is routine at busy hour and
   unusual at 04:00.
3. Compare the affected entity against unaffected peers at the same timestamps.
4. Require several consecutive samples before calling a change real.

## Reference thresholds
| Metric | Concern |
|---|---|
| `availability_pct` | below 99 |
| `prb_utilization_pct` | above 90 |
| `packet_loss_pct` | above 1 |
| `latency_ms` on a link | more than twice baseline |

## Cautions
- Thresholds start an investigation. They do not conclude one.
- Check for sample gaps before trusting a mean computed over few samples.
