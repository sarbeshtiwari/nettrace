"""Source-specific normalizers: raw records in, canonical evidence out.

One module per source, because the sources genuinely differ. An alarm is a point-in-time
record with its own identifier; a KPI finding covers a window and is derived from thousands
of samples; a topology fact has no timestamp at all. A single generic normalizer would
either lose those distinctions or grow a branch per source anyway.
"""
