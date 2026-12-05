import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import test from "node:test";

test("panel state and receipt regressions in the Node VM", () => {
  const suite = fileURLToPath(new URL("../../../tests/test_mcp_view.cjs", import.meta.url));
  // Keep the standalone VM suite usable on Node releases where VM modules are experimental.
  const env = { ...process.env };
  delete env.NODE_TEST_CONTEXT;
  execFileSync(process.execPath, ["--experimental-vm-modules", "--test", suite], { stdio: "inherit", env });
});
