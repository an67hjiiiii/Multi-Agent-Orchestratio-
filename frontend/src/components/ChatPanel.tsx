import type { ConversationDetail, ConversationMessage, RunMetrics, RunRecord, RunStatus } from "../types/api";
import { ChatComposer } from "./ChatComposer";
import { getStatusTone, normalizeStatus, StatusBadge } from "./StatusBadge";
import { messagesForConversation, productAnswerText } from "../app/chatModel.mjs";

interface ChatPanelProps {
  researchMode: boolean;
  run: RunRecord | null;
  conversation: ConversationDetail | null;
  conversationRuns: Record<string, RunRecord>;
  activeConversationId?: string | null;
  onSelectRun: (runId: string) => void;
  pendingQuestion?: string | null;
  condition?: string;
  provider?: string;
  isRunning: boolean;
  isImporting: boolean;
  sourceNotice: string | null;
  onSubmit: (message: string) => Promise<void>;
  onImport: (file: File) => Promise<void>;
}

const statusDescriptions: Record<string, string> = {
  READY: "Ready for a new question",
  RUNNING: "Retrieving evidence and generating an answer",
  COMPLETE: "Answer ready",
  PARTIAL: "Answer needs review",
  NO_EVIDENCE: "No validated evidence found",
  FAILED: "Run failed",
};

export function getChatStatus(run: RunRecord | null, isRunning: boolean): RunStatus {
  return isRunning ? "RUNNING" : run?.status ?? "READY";
}

export function formatMetricValue(
  value: number | string | null | undefined,
  suffix = "",
): string {
  if (value === null || value === undefined || value === "") return "—";
  const formatted = typeof value === "number" ? new Intl.NumberFormat().format(value) : value;
  return `${formatted}${suffix}`;
}

function unique(values: string[]): string[] {
  return Array.from(new Set(values.filter(Boolean)));
}

function statusDescription(status: RunStatus): string {
  return statusDescriptions[normalizeStatus(status)] ?? "Run status received";
}

function RunStatusCard({
  run,
  status,
  condition,
  provider,
}: {
  run: RunRecord | null;
  status: RunStatus;
  condition: string;
  provider: string;
}) {
  const normalizedStatus = normalizeStatus(status);
  const runId = run?.run_id;

  return (
    <section className={`run-status-card run-status-${getStatusTone(normalizedStatus)}`} aria-label="Current run status">
      <div className="run-status-summary">
        <span className="run-status-kicker">Run status</span>
        <div className="run-status-value">
          <StatusBadge status={normalizedStatus} />
          <span>{statusDescription(normalizedStatus)}</span>
        </div>
      </div>
      <dl className="run-status-meta">
        <div><dt>Condition</dt><dd>{run?.condition ?? condition}</dd></div>
        <div><dt>Profile</dt><dd>{run?.implementation_profile ?? "vanilla-rag"}</dd></div>
        <div><dt>Provider</dt><dd>{run?.provider ?? provider}</dd></div>
        <div><dt>Run</dt><dd title={runId}>{runId ? runId.slice(-8) : "pending"}</dd></div>
      </dl>
    </section>
  );
}

function RuntimeMetrics({ metrics }: { metrics?: RunMetrics }) {
  const totalTokens = metrics?.total_tokens ?? (
    typeof metrics?.input_tokens === "number" && typeof metrics.output_tokens === "number"
      ? metrics.input_tokens + metrics.output_tokens
      : undefined
  );
  const entries = [
    ["Latency", formatMetricValue(metrics?.latency_ms, " ms")],
    ["LLM calls", formatMetricValue(metrics?.llm_calls)],
    ["Tokens", formatMetricValue(totalTokens)],
    ["Selected chunks", formatMetricValue(metrics?.selected_chunks)],
    ["Valid citations", formatMetricValue(metrics?.citations_valid)],
  ] as const;
  const hasValues = entries.some(([, value]) => value !== "—");

  return (
    <section className="run-metrics" aria-label="Basic runtime metrics">
      <div className="run-metrics-heading"><span>Runtime metrics</span><span>Quality not evaluated</span></div>
      {hasValues ? (
        <div className="run-metrics-grid">
          {entries.map(([label, value]) => <div className="run-metric" key={label}><span>{label}</span><strong>{value}</strong></div>)}
        </div>
      ) : <p className="run-metrics-empty">This run did not return runtime measurements.</p>}
    </section>
  );
}

function AnswerBlock({ run, citations }: { run: RunRecord; citations: string[] }) {
  const missingInformation = unique((run.task_results ?? []).flatMap((result) => result.missing_information ?? []));
  const invalidCitations = unique((run.task_results ?? []).flatMap((result) => result.invalid_citations ?? []));
  const answer = run.answer?.trim();

  return (
    <section className={`answer-block answer-${getStatusTone(run.status)}`} aria-label="Research answer">
      <div className="answer-heading">
        <div className="answer-heading-identity">
          <span className="answer-avatar" aria-hidden="true">LR</span>
          <div><span className="message-label">Research answer</span><span className="answer-meta">Condition {run.condition ?? "A"} · source-grounded</span></div>
        </div>
        <StatusBadge status={run.status} />
      </div>
      {answer ? <p className="answer-copy">{answer}</p> : run.error ? <p className="answer-error" role="alert">{run.error}</p> : <p className="answer-copy answer-copy-muted">No answer was returned for this run.</p>}
      {missingInformation.length > 0 && <div className="answer-note"><strong>Missing information</strong><span>{missingInformation.join(" · ")}</span></div>}
      {citations.length > 0 && <div className="answer-citations"><span className="citation-label">Validated citations</span>{citations.map((citation) => <span className="citation-chip" key={citation}>{citation}</span>)}</div>}
      {invalidCitations.length > 0 && <p className="citation-warning">{invalidCitations.length} citation{invalidCitations.length === 1 ? "" : "s"} were excluded because their locators could not be validated.</p>}
      <RuntimeMetrics metrics={run.metrics} />
    </section>
  );
}

function PendingAnswer({ researchMode = true }: { researchMode?: boolean }) {
  return (
    <section className="answer-block answer-pending" aria-label="Answer in progress">
      <div className="answer-heading">
        <div className="answer-heading-identity"><span className="answer-avatar" aria-hidden="true">{researchMode ? "LR" : "AI"}</span><div><span className="message-label">{researchMode ? "Research answer" : "CAP1_AI"}</span><span className="answer-meta">{researchMode ? "Waiting for the bounded local run" : "Preparing a grounded response"}</span></div></div>
        <StatusBadge status="RUNNING" />
      </div>
      <p className="answer-copy answer-copy-muted">Retrieving local evidence and validating citations…</p>
    </section>
  );
}

function ProductConversation({
  conversation,
  conversationRuns,
  activeConversationId,
  pendingQuestion,
  isRunning,
  onSelectRun,
}: {
  conversation: ConversationDetail | null;
  conversationRuns: Record<string, RunRecord>;
  activeConversationId: string | null;
  pendingQuestion: string | null;
  isRunning: boolean;
  onSelectRun: (runId: string) => void;
}) {
  if (activeConversationId && !conversation) {
    return <div className="product-conversation-loading" role="status">Loading conversation…</div>;
  }
  const messages = messagesForConversation(conversation, activeConversationId);
  if (messages.length === 0 && !pendingQuestion && !isRunning) {
    return (
      <div className="welcome-state">
        <div className="welcome-kicker">CAP1_AI · LOCAL KNOWLEDGE</div>
        <h2>Ask about your knowledge.</h2>
        <p>Upload a source or ask a question grounded in the READY sources in your private workspace.</p>
        <div className="welcome-prompts" aria-label="Example questions">
          <span>“What database is authoritative for product state?”</span>
          <span>“What does the architecture source say about the API?”</span>
        </div>
      </div>
    );
  }
  return (
    <article className="product-conversation-thread">
      {messages.map((message: ConversationMessage) => {
        if (message.role === "USER") {
          return (
            <div className="user-message product-user-message" key={message.message_id}>
              <span className="message-label">You</span>
              <p>{message.content}</p>
            </div>
          );
        }
        const run = message.run_id ? conversationRuns[message.run_id] : undefined;
        const citations = Array.from(new Set((run?.task_results ?? []).flatMap((result) => result.citations ?? [])));
        return (
          <section className={`product-answer answer-${getStatusTone(run?.status ?? "COMPLETE")}`} key={message.message_id}>
            <div className="product-answer-heading">
              <div className="answer-heading-identity">
                <span className="answer-avatar" aria-hidden="true">AI</span>
                <div><span className="message-label">CAP1_AI</span><span className="answer-meta">Grounded response</span></div>
              </div>
              {run && <StatusBadge status={run.status} />}
            </div>
            <p className="answer-copy product-answer-copy">{productAnswerText(message.content, run ?? null)}</p>
            {citations.length > 0 && (
              <div className="answer-citations product-citations">
                <span className="citation-label">Sources</span>
                {citations.map((citation) => <span className="citation-chip" key={citation}>{citation}</span>)}
              </div>
            )}
            {run && <button type="button" className="text-button product-run-details" onClick={() => onSelectRun(run.run_id)}>Open run details</button>}
          </section>
        );
      })}
      {pendingQuestion && (
        <>
          <div className="user-message product-user-message product-pending-message"><span className="message-label">You</span><p>{pendingQuestion}</p></div>
          {isRunning && <PendingAnswer researchMode={false} />}
        </>
      )}
    </article>
  );
}

export function ChatPanel({
  researchMode,
  run,
  conversation,
  conversationRuns,
  onSelectRun,
  activeConversationId = null,
  pendingQuestion = null,
  condition = "A",
  provider = "local",
  isRunning,
  isImporting,
  sourceNotice,
  onSubmit,
  onImport,
}: ChatPanelProps) {
  const status = getChatStatus(run, isRunning);
  const citations = unique((run?.task_results ?? []).flatMap((result) => result.citations ?? []));

  return (
    <main className="chat-panel">
      <div className="chat-header">
        <div>
          <p className="eyebrow">{researchMode ? "M0 research console" : "CAP1_AI / Local RAG Lab"}</p>
          <h1>{researchMode ? "Explore your evidence" : "Conversation Workspace"}</h1>
        </div>
        <div className="chat-header-note">
          <StatusBadge status={status} compact />
          <span>Runs stay on this machine</span>
        </div>
      </div>

      <div className="conversation" aria-live="polite" aria-busy={isRunning}>
        {!researchMode ? (
          <ProductConversation
            conversation={conversation}
            conversationRuns={conversationRuns}
            activeConversationId={activeConversationId}
            pendingQuestion={pendingQuestion}
            isRunning={isRunning}
            onSelectRun={onSelectRun}
          />
        ) : (
        <>
        {!run && !pendingQuestion && !isRunning ? (
          <div className="welcome-state">
            <div className="welcome-kicker">LOCAL MULTI-AGENT RAG</div>
            <h2>Start with a focused research question.</h2>
            <p>
              Import a text source, then run a question to inspect the answer, evidence trace,
              and runtime metrics together.
            </p>
            <div className="welcome-prompts" aria-label="Example research questions">
              <span>“What risks are documented in this corpus?”</span>
              <span>“Summarize the API architecture evidence.”</span>
            </div>
          </div>
        ) : (
          <article className="conversation-thread">
            <div className="user-message">
              <div className="message-topline">
                <span className="message-label">You</span>
                {isRunning && <span className="message-state">New run in progress</span>}
              </div>
              <p>{pendingQuestion ?? run?.query ?? "Research question"}</p>
            </div>
            <RunStatusCard run={run} status={status} condition={condition} provider={provider} />
            {isRunning || !run ? <PendingAnswer /> : <AnswerBlock run={run} citations={citations} />}
          </article>
        )}

        {isRunning && (
          <div className="running-callout" role="status">
            <span className="loading-bar" aria-hidden="true" />
            <span>Running the local pipeline and assembling evidence…</span>
          </div>
        )}
        </>
        )}
      </div>

      <div className="composer-dock">
        {sourceNotice && <div className="source-notice" role="status">{sourceNotice}</div>}
        <ChatComposer researchMode={researchMode} isRunning={isRunning} isImporting={isImporting} onSubmit={onSubmit} onImport={onImport} />
      </div>
    </main>
  );
}
