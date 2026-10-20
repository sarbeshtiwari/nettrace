# Alarm Triage

How to work a fresh alarm before committing to a line of investigation.

## Steps
1. Read the triggering alarm: entity, type, severity, time raised.
2. Establish the blast radius from the topology: what depends on that entity.
3. Pull all alarms in a window either side and group them by entity.
4. Find the common ancestor of the alarming entities. That entity is the first root-cause
   candidate.
5. Separate standing alarms from ones that cleared. Repeated clearing alarms indicate
   flapping.
6. Note which data sources are missing or incomplete.

## Cautions
- The loudest entity is usually a symptom, not a cause. Causes are often quieter and
  further upstream.
- Every incident contains unrelated benign alarms. Low-severity alarms on entities with no
  dependency relationship to the fault are usually background.
