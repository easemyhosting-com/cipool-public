import { rmSync } from "node:fs";

/** Remove the scratch folder the config created for the preview's throwaway SQLite database. */
export default function teardown() {
  const scratch = process.env.CIPOOL_E2E_TMPDIR;
  if (scratch && process.env.CIPOOL_E2E_CREATED === "1") rmSync(scratch, { recursive: true, force: true });
}
