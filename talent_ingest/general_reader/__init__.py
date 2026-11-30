"""General leadership-page reader: capture -> model extraction -> deterministic checks -> diff.

One reader for every company type, instead of one adapter per company. The model only
proposes names and titles; nothing it returns is trusted until the checks locate the exact
name and title on the captured page. This package has no database write path.
"""
