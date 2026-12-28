# Configuration

A `mimry.toml` at the repository root controls which files are indexed.
Commit it so everyone on the team gets the same index.

```toml
[index]
include = ["src/**", "docs/**"]            # index only these paths
exclude = ["**/fixtures/**", "legacy/**"]  # never index these paths
max_file_bytes = 2_000_000                 # size limit per file (default 1 MB)

[index.languages]
".inc" = "php"                             # parse .inc files as PHP
".h" = "cpp"                               # parse .h headers as C++ instead of C

[markdown]
ids = ["C\\d+", "T\\d+"]                  # IDs that name a table row or heading
```

MIMRY always skips folders named `build`, `bin`, `obj`, `dist`, `target`, `node_modules` and `vendor`, at any depth, along with caches and virtual environments.
`include` does not bring them back, so MSBuild project and props files in `build/`, such as `build/Common.props`, get no symbols.

## Markdown IDs

`[markdown] ids` is off by default, and it makes IDs in Markdown files symbols.
A table row whose first cell is exactly an ID, with or without backticks, bold or a link around it, becomes a symbol named by the ID, with the row's text as its detail.
A heading that starts with an ID is named by the ID too, with the heading as its detail.
Each backticked path in such a row that is an indexed file becomes a link, so `mimry symbol C10` shows the row and its files, and `mimry related` on the ID or the document lists them.
Fenced code blocks are skipped, and a row or heading whose text holds a secret is not stored.

Each pattern is a small part of regular expressions: letters, digits, `_` and `-`, `\d`, `\w`, character classes such as `[A-Z]`, and the repeats `?`, `+`, `*` and `{m,n}`.
A pattern may be at most 64 characters, with at most two repeats, and it may not use groups, alternatives, `.` or anchors, so matching cannot backtrack.
A pattern outside that syntax is ignored, and the index prints one warning naming it.
Editing the patterns takes effect on the next command, with no manual reindex.
