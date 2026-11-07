import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

test("file picker advertises only formats supported by ingestion", async () => {
  const composer = await readFile(
    new URL("../src/components/ChatComposer.tsx", import.meta.url),
    "utf8",
  );
  const accept = composer.match(/accept="([^"]+)"/)?.[1];

  assert.ok(accept, "ChatComposer must declare an upload accept list");
  assert.deepEqual(accept.split(","), [".txt", ".md", ".markdown", ".pdf"]);
});
