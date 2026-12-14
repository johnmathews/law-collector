"""Collectors: one package per source, each with a `source.toml` and a collector class.

The contract lives in `lawc.collectors.base`, the `source.toml` schema in
`lawc.collectors.source_config`, and discovery of the source packages in
`lawc.collectors.registry`. `_template/` is what `lawc new-source` copies.
docs/collectors.md explains how they fit together.
"""
