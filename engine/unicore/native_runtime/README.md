# [unicore] isolated native diagnostic dependency

This private subpackage pins @anthropic-ai/claude-agent-sdk 0.3.311 and its full
registry integrity lock. It does not change a repository-root npm manifest.
Node >=18.14 is required. Tested Node22 Linux and Node26 Mac.

Install from this directory:

    npm ci --ignore-scripts --omit=optional --no-audit --no-fund
    node check-runtime.mjs

For a prepared cache, add --offline --cache=/absolute/scoped/cache. An empty or
incomplete cache must fail; do not silently fall back to network. Initial public
registry retrieval is a separate authorized setup action. No npm credentials,
API keys, Claude login or model request are needed. Native CLI optional packages
are intentionally omitted: the unchanged native CLI lives in the selected image.

Loader uses direct ./node_modules paths and exact local package version metadata.
It never falls back to an ancestor/global SDK. Missing/mismatched dependency
returns unavailable before native container create. This version check is not a
signature check for arbitrary post-install tampering; npm ci verifies lockfile
integrity during installation and the host installation remains trusted.

check-runtime performs import/API checks only. Native-doctor additionally tests
control initialize with network none and 0 prompts. Neither enables live tasks.
The Docker runtime, reviewed image and owner-private runtime JSON are separate
required setup. This package does not install or modify a global CLI or login.

Reproducibility evidence: two clean Mac offline installs and one clean Linux
network-none offline install compare installed regular-file hashes (excluding
npm's generated .package-lock.json and executable symlinks). No claim is made
about byte-identical container image rebuilds or authenticated model execution.
