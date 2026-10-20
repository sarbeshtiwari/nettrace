# Certificate Expiry

Applies when authentication fails across many sites at once.

## Symptoms
- `tls_handshake_failure_rate_high` and `certificate_expired` on a core node.
- `core.tls` logs certificate verification failures naming a serial number.
- Subscriber attach failures at sites behind that core.
- Active users and throughput fall, and radio utilisation falls with them.

## Checks
1. Read the configuration audit trail for `tls_certificate` records on the core and compare
   `service_certificate_not_after` against the incident start.
2. Confirm the affected sites all sit behind the same core, via the dependency chain.
3. Confirm cells are still on air: availability degraded, not zero.

## Cautions
- The decisive evidence is a configuration record, not an alarm. Alarms alone show many
  site symptoms and no cause.
- Many sites failing together does not mean many faults. Find the common ancestor.

## Remediation
Renew and deploy the certificate, then restart the affected service endpoints.
