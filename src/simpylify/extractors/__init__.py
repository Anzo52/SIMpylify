"""Record, object, and file extractors returning (CSV rows, error descriptions).

Each module defines COLUMNS for its output schema. Extractors preserve partial
results; error descriptions and exported payloads must be treated as sensitive.
"""
