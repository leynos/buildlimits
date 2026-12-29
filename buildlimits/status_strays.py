"""Translate legacy stray-process fields at the status document boundary.

The legacy kache field retains its display wording for saved status documents.
Other observers use the backend-neutral field.
"""

STRAY_FIELDS = (("stray_kache_processes", "kache"), ("stray_cache_processes", "cache"))
