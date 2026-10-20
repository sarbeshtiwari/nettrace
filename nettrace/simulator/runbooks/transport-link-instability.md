# Transport Link Instability

Applies when a transport link repeatedly loses and regains connectivity.

## Symptoms
- Multiple `link_down` alarms that each clear within minutes.
- A `link_instability` alarm once the element manager counts enough transitions.
- Packet loss and latency that spike and recover rather than staying bad.
- Sites behind the link report intermittent backhaul degradation.

## Checks
1. Count `link_down` alarms for the link across the window: several short outages, not one.
2. Confirm each has a `cleared_at` timestamp.
3. Check `transport.bfd` logs for repeated session down and up pairs.
4. Compare cell throughput against cell PRB utilisation. Traffic collapsing while radio
   utilisation holds points behind the radio, at transport.

## Cautions
- Any single KPI sample may look healthy. Judge the pattern across the window.
- Check the link medium in the topology. Microwave links are more flap-prone.

## Remediation
Raise a transport fault, request a path check, and consider a traffic reroute if available.
