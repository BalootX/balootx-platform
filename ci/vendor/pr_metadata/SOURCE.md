# Shared PR metadata tools

This snapshot comes from shared delivery tools revision `c2ebd99b65665b6d7046d0747d037dba6d274e3a`. The CI gate and the release command import the same PR metadata parser. The [checksum manifest](SHA256SUMS) pins the exported files.

Refresh the files together from reviewed Git blobs in the shared tools directory. Copy `pr_format_check.py` and `release_notes.py`. The parser export takes the PR constants and the functions from `is_exempt_author` through `pr_format_gaps` from `standard_checks.py`. At the pinned revision those ranges are lines 169–225 and 273–902. The export adds the module docstring and its four standard-library imports. It omits the historical comment on line 172 and the historical issue reference on line 176. The release generator export also omits its historical issue reference.

Update the revision above and run `sha256sum pr_format_check.py release_notes.py standard_checks.py > SHA256SUMS` from this directory. Hosted preflight verifies the pins and exercises both commands with the same PR metadata.
