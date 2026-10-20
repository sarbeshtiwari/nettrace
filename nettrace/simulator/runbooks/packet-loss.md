# Packet Loss

Applies when a transport link reports elevated packet loss.

## Symptoms
- `packet_loss_pct` above 1% on a link.
- Throughput reduction at sites behind it.
- Retransmission and session errors in `transport.*` logs.

## Checks
1. Establish whether loss is sustained or intermittent. Intermittent suggests flapping.
2. Compare loss against latency on the same link.
3. Identify sites and cells downstream via the dependency chain.
4. Confirm the radio side is healthy, to rule out a cell-local cause.

## Cautions
- Loss below roughly 0.1% is normal background and explains nothing.

## Remediation
Raise a transport fault with the measured loss profile and the affected path.
