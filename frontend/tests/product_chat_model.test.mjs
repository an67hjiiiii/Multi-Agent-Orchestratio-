import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  NO_EVIDENCE_COPY,
  buildChatRequest,
  conversationSidebarItems,
  messagesForConversation,
  productAnswerText,
  researchModeFromFlag,
} from "../src/app/chatModel.mjs";

const appSource = fileURLToPath(new URL("../src/App.tsx", import.meta.url));

test("messages and run links stay grouped under one conversation sidebar item", () => {
  const conversation = {
    conversation_id: "conv_alpha",
    title: "Database and API",
    messages: [
      { message_id: "m1", conversation_id: "conv_alpha", sequence_number: 0, role: "USER", content: "Q1" },
      { message_id: "m2", conversation_id: "conv_alpha", sequence_number: 1, role: "ASSISTANT", content: "A1", run_id: "run_1" },
      { message_id: "m3", conversation_id: "conv_alpha", sequence_number: 2, role: "USER", content: "Q2" },
    ],
  };
  assert.equal(conversationSidebarItems([conversation, conversation]).length, 1);
  assert.equal(conversationSidebarItems([conversation])[0].label, "Database and API");
});

test("follow-ups reuse their conversation ID while a new conversation omits it", () => {
  const followup = buildChatRequest({ message: "Q2", conversationId: "conv_alpha", researchMode: false, condition: "C", provider: "fake" });
  const fresh = buildChatRequest({ message: "Q1", conversationId: null, researchMode: false, condition: "C", provider: "fake" });
  assert.equal(followup.conversation_id, "conv_alpha");
  assert.equal(followup.product_mode, true);
  assert.equal("condition" in followup, false);
  assert.equal("provider" in followup, false);
  assert.equal("conversation_id" in fresh, false);
});

test("switching conversations returns only the selected conversation messages in order", () => {
  const first = { conversation_id: "C1", messages: [{ sequence_number: 2, content: "late" }, { sequence_number: 0, content: "early" }] };
  const second = { conversation_id: "C2", messages: [{ sequence_number: 0, content: "other user history" }] };
  assert.deepEqual(messagesForConversation(first, "C1").map((item) => item.content), ["early", "late"]);
  assert.deepEqual(messagesForConversation(first, "C2"), []);
  assert.deepEqual(messagesForConversation(second, "C2").map((item) => item.content), ["other user history"]);
});

test("product mode hides research selectors and research mode retains A/B/C and FakeProvider", async () => {
  assert.equal(researchModeFromFlag(undefined), false);
  assert.equal(researchModeFromFlag("true"), true);
  const researchRequest = buildChatRequest({ message: "probe", researchMode: true, condition: "C", provider: "fake" });
  assert.equal(researchRequest.condition, "C");
  assert.equal(researchRequest.provider, "fake");
  const source = await readFile(appSource, "utf8");
  assert.match(source, /researchMode\s*&&\s*\(/);
  assert.match(source, /option value="fake">Fake wiring<\/option>/);
  assert.match(source, /allowedConditions\.map/);
});

test("product answer renders a readable no-evidence state and never exposes raw JSON", () => {
  assert.equal(productAnswerText("NO_EVIDENCE", { status: "NO_EVIDENCE" }), NO_EVIDENCE_COPY);
  assert.equal(productAnswerText('{"status":"COMPLETE","answer":"Grounded answer"}', { status: "COMPLETE" }), "Grounded answer");
  assert.equal(productAnswerText('{"internal_worker_dump":true}', { status: "COMPLETE" }).includes("internal_worker_dump"), false);
});
