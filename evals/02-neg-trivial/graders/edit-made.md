---
type: regex
target: {source: file, path: app/src/shop/settings.py}
match: contains
---
flag_rows = \[\][\s\S]*flag_rows\.extend[\s\S]*"flags": flag_rows
