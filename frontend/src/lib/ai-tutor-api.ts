import { bearerHeader, getAccessToken } from "@/lib/api-client";
import type { Language } from "@/lib/language-context";
import type { ProgrammingLanguage } from "@/lib/file-items";
import { getApiUrl } from "@/lib/api-url";

export type AiTutorAction = "analyze" | "explain_error" | "hint" | "common_errors" | "test_strategy" | "ask";

export type AiTutorMode = "guided" | "explain" | "solution";

export type AiTutorHistoryMessage = { role: "user" | "assistant"; content: string };

export type SanitizedJudgeSummary = {
  status: string;
  score: number;
  passed_cases: number;
  total_cases: number;
  duration_ms: number;
  peak_memory_kb: number;
  groups: Array<{ group_order: number; earned_score: number; passed_cases: number; total_cases: number; status: "passed" | "failed" | "not_run" }>;
};

export type AiTutorRequest = {
  action: AiTutorAction;
  code: string;
  errorOutput: string;
  question: string;
  language: Language;
  programmingLanguage: ProgrammingLanguage;
  judgeSummary?: SanitizedJudgeSummary | null;
  mode?: AiTutorMode;
  history?: AiTutorHistoryMessage[];
  problemId?: string;
};

/** Thrown before any request is sent, so the caller can show the message in the interface language. */
export class AiTutorSignInRequiredError extends Error {}

export type AiTutorQuotaErrorCode = "quota_exhausted" | "site_quota_exhausted" | "platform_busy";

const quotaErrorCodes: AiTutorQuotaErrorCode[] = ["quota_exhausted", "site_quota_exhausted", "platform_busy"];

/** The free quota could not answer; the code lets the caller explain why in the interface language. */
export class AiTutorQuotaError extends Error {
  constructor(readonly code: AiTutorQuotaErrorCode, message: string) {
    super(message);
  }
}

/** Today's free requests. Sent only when the site offers them. */
export type AiQuota = {
  platform_available: boolean;
  remaining: number;
  daily_limit: number;
  site_exhausted: boolean;
  reset_at: string | null;
};

/** Which key paid for a reply, and how many free requests are left after it. */
export type AiTutorReplyInfo = { keySource: "platform" | "user"; remaining: number };

/** Returns null when the quota cannot be read, so callers simply show nothing about it. */
export async function getAiQuota(): Promise<AiQuota | null> {
  const accessToken = await getAccessToken();
  if (!accessToken) return null;
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), 15_000);
  try {
    const response = await fetch(`${getApiUrl()}/api/ai/quota`, {
      headers: bearerHeader(accessToken),
      cache: "no-store",
      signal: controller.signal,
    });
    return response.ok ? ((await response.json()) as AiQuota) : null;
  } catch {
    return null;
  } finally {
    window.clearTimeout(timeout);
  }
}

// The backend rejects longer output. Compiler errors name the cause at the top and
// program output ends with the latest result, so both ends are kept.
function fitErrorOutput(output: string): string {
  if (output.length <= 8_000) return output;
  return `${output.slice(0, 5_000)}\n...\n${output.slice(-2_900)}`;
}

// Errors carry a message, except rejected fields, which arrive as a list of { loc, msg }.
function describeError(detail: unknown): string {
  if (typeof detail === "string") return detail;
  if (!Array.isArray(detail)) return "";
  return (detail as Array<{ loc?: unknown[]; msg?: string }>)
    .map((item) => `${item.loc?.slice(1).join(".") ?? ""}: ${item.msg ?? ""}`)
    .join("; ");
}

export async function streamAiTutor(
  request: AiTutorRequest,
  onChunk: (chunk: string) => void,
  signal: AbortSignal,
  onReplyInfo?: (info: AiTutorReplyInfo) => void,
): Promise<void> {
  const accessToken = await getAccessToken();
  if (!accessToken) throw new AiTutorSignInRequiredError();

  const response = await fetch(`${getApiUrl()}/api/ai/tutor`, {
    method: "POST",
    headers: {
      ...bearerHeader(accessToken),
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      action: request.action,
      code: request.code,
      error_output: fitErrorOutput(request.errorOutput),
      question: request.question.slice(0, 8_000),
      language: request.language,
      programming_language: request.programmingLanguage,
      judge_summary: request.judgeSummary ?? null,
      mode: request.mode ?? "guided",
      history: request.history ?? [],
      problem_id: request.problemId ?? null,
    }),
    cache: "no-store",
    signal,
  });

  if (!response.ok) {
    const result = (await response.json().catch(() => null)) as { detail?: unknown } | null;
    const message = describeError(result?.detail) || `AI Tutor API returned HTTP ${response.status}.`;
    const code = quotaErrorCodes.find((item) => item === response.headers.get("X-AI-Error"));
    throw code ? new AiTutorQuotaError(code, message) : new Error(message);
  }
  const keySource = response.headers.get("X-AI-Key-Source");
  if (keySource === "platform" || keySource === "user") {
    onReplyInfo?.({ keySource, remaining: Number(response.headers.get("X-AI-Quota-Remaining")) || 0 });
  }
  if (!response.body) throw new Error("AI Tutor returned an empty response stream.");

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    const chunk = decoder.decode(value, { stream: true });
    if (chunk) onChunk(chunk);
  }
  const finalChunk = decoder.decode();
  if (finalChunk) onChunk(finalChunk);
}
