# Source literal parser runtime

Use Python 3.13 with `jsonschema` and the [hosted Node.js pin](source-literal-node-version). The pinned Babel package supports Node.js 22.18 or later on the 22.x line, or Node.js 24.11 or later. The scanner consumes Git blobs as parser data.

Materialize these files together from the trusted base commit in the same layout before invoking `ci/source_literals.py` against the candidate checkout.

- `ci/source_literals.py`
- `ci/source_literal_js.mjs`
- `ci/vendor/babel-parser-8.1.3.mjs.gz.b64`
- `ci/vendor/babel-parser.LICENSE`

The scanner reads Git attributes and the allowlist schema from the event base. It reads source and allowlist blobs from the exact event candidate. Its parser process loads the packaged module beside the trusted worker, verifies its decompressed SHA-256, and treats candidate text as parser data. The public push guard also unpacks and screens the packaged text. Provisioning uses the files above and the Node runtime directly.

Every [allowlist entry](source-literal-allowlist.json) must match a screened literal exactly in its named source file. Remove the entry in the same change that removes its last matching literal.

The [Foundry lock](../src/baloot_platform/service/foundry_dashboard/package-lock.json) pins `@babel/parser` 8.1.3. The registry archive referenced by the lock has integrity `sha512-v3ck2WN7jn8gEJlEfIDEwTM8dCBjOac1CZjolvB6/r0O1ome6E7xS2cDQEOQqESRQZWWrLrhnjxD0qjmZ8QBgg==`. The compressed copy contains the archive's unmodified `package/lib/index.js`, with SHA-256 `89f8791c98786ef68ac50f0ec9cc3c09e9061132c75d8d9a6f5a3f54f0cdb7a9`. This module is the complete executable parser. The accompanying MIT license is the archive's `package/LICENSE`, with SHA-256 `2e97627cb278aa7556fb9e8817368302301a595b6c7582512b8d74c57b773652`. [Registry archive](https://registry.npmjs.org/@babel/parser/-/parser-8.1.3.tgz)
