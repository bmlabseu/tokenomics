#!/usr/bin/env node
// SPDX-License-Identifier: Apache-2.0
//
// openapi-typescript overwrites its output file wholesale on every run, so a
// header hand-added to the generated file would be lost the next time
// `generate` runs. Applied as a post-processing step instead, so the
// Apache-2.0 carve-out LICENSING.md documents for this package stays on the
// file that actually exists on disk, not just the ones a human last edited.

import { readFileSync, writeFileSync } from "node:fs";

const HEADER = "// SPDX-License-Identifier: Apache-2.0\n";

for (const path of process.argv.slice(2)) {
  const content = readFileSync(path, "utf8");
  if (!content.startsWith(HEADER)) {
    writeFileSync(path, HEADER + content);
  }
}
