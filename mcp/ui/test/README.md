# Bridge panel tests

Run the dictionary and panel state tests from the repository root with `node --test mcp/ui/test/*.mjs`.
The runner includes the standalone VM regressions in `tests/test_mcp_view.cjs`.

## Chrome and official MCP Apps SDK

The matrix uses the SDK pinned by the UI lockfile. It loads the generated app from the real stdio MCP resource, then runs the resource inside a sandboxed iframe connected to the SDK's `AppBridge` and `PostMessageTransport`. Its Codex catalog is a synthetic fixture. Python 3.10+, Node.js 22+, npm, and an existing Chrome binary are required.

Prepare private dependencies and artifacts outside the checkout. Update the Chrome path for your system.

```bash
export TMPDIR=/private/tmp
scratch=$(mktemp -d "$TMPDIR/bridge-panel.XXXXXXXX")
cp mcp/ui/package.json mcp/ui/package-lock.json "$scratch/"
npm ci --prefix "$scratch" --cache "$scratch/npm-cache" --no-audit --no-fund
mkdir "$scratch/browser-deps"
npm install --prefix "$scratch/browser-deps" --cache "$scratch/npm-cache" \
  --no-audit --no-fund --save-exact playwright-core@1.56.1
export BRIDGE_UI_NODE_MODULES="$scratch/node_modules"
export BRIDGE_MATRIX_SCRATCH="$scratch"
export BRIDGE_MATRIX_PLAYWRIGHT="$scratch/browser-deps"
export BRIDGE_MATRIX_CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
node mcp/ui/build.mjs --check
node mcp/ui/test/sdk-matrix.js > "$scratch/sdk-matrix.log" 2>&1
```

The matrix logs its evidence directory. Screenshots, temporary Codex and Bridge homes, and the browser dependencies stay under the scratch directory.
