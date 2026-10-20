# Latency Spike

Applies when latency rises without a corresponding availability loss.

## Symptoms
- `latency_ms` above baseline on a link or a cell.
- Availability unaffected.

## Checks
1. Decide whether the rise is load-driven or fault-driven: check PRB utilisation on cells
   and packet loss on links at the same timestamps.
2. Compare against the pre-incident baseline for the same time of day. Traffic follows a
   daily curve, so compare like with like.
3. Check for concurrent transport instability.

## Cautions
- Latency rising with utilisation is capacity. Latency rising with packet loss is
  transport. The two have different root causes and different fixes.

## Remediation
Route to capacity or transport depending on the corroborating evidence.
