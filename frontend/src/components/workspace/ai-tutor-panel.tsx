"use client";

import Link from "next/link";
import { type FormEvent, useCallback, useEffect, useRef, useState } from "react";

import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { AiTutorQuotaError, AiTutorSignInRequiredError, getAiQuota, streamAiTutor, type AiQuota, type AiTutorAction, type AiTutorHistoryMessage, type AiTutorMode, type AiTutorQuotaErrorCode, type SanitizedJudgeSummary } from "@/lib/ai-tutor-api";
import { useAuth } from "@/lib/auth-context";
import { useLanguage } from "@/lib/language-context";
import type { ProgrammingLanguage } from "@/lib/file-items";
import { loadPageState, pageStateKey, savePageState } from "@/lib/page-state";
import { sectionPaths } from "@/lib/routes";

import { AiMessage } from "./ai-message";

type TutorMessage = {
  id: string;
  role: "user" | "assistant";
  content: string;
  /** The content is an error notice, not a reply, so it is never sent back as history. */
  failed?: boolean;
  /** The free quota ran out, so the notice links to the own-key settings. */
  quotaExhausted?: boolean;
};

type TutorDraftState = { messages: TutorMessage[]; question: string; mode?: AiTutorMode };

const actions: AiTutorAction[] = ["analyze", "explain_error", "hint", "common_errors"];
const modes: AiTutorMode[] = ["guided", "explain", "solution"];

// Matches the limits the backend enforces on conversation history.
const historyExchanges = 3;
const historyMessageLength = 2000;

const quotaMessages = {
  quota_exhausted: "aiQuotaExhaustedMessage",
  site_quota_exhausted: "aiSiteQuotaExhaustedMessage",
  platform_busy: "aiPlatformBusyMessage",
} as const satisfies Record<AiTutorQuotaErrorCode, string>;

function messageId(): string {
  return typeof crypto !== "undefined" && "randomUUID" in crypto
    ? crypto.randomUUID()
    : `${Date.now()}-${Math.random()}`;
}

function isTutorDraftState(value: unknown): value is TutorDraftState {
  if (!value || typeof value !== "object") return false;
  const state = value as { messages?: unknown; question?: unknown; mode?: unknown };
  return typeof state.question === "string"
    && (state.mode === undefined || modes.includes(state.mode as AiTutorMode))
    && Array.isArray(state.messages)
    && state.messages.every((message) => Boolean(message)
      && typeof message === "object"
      && typeof (message as TutorMessage).id === "string"
      && ["user", "assistant"].includes((message as TutorMessage).role)
      && typeof (message as TutorMessage).content === "string");
}

/** Groups each question with the reply that follows it. */
function toExchanges(messages: TutorMessage[]): TutorMessage[][] {
  const exchanges: TutorMessage[][] = [];
  for (const message of messages) {
    if (message.role === "user" || exchanges.length === 0) exchanges.push([message]);
    else exchanges[exchanges.length - 1].push(message);
  }
  return exchanges;
}

function toHistory(messages: TutorMessage[]): AiTutorHistoryMessage[] {
  return toExchanges(messages)
    .filter((exchange) => exchange.length === 2 && exchange[1].content && !exchange[1].failed)
    .slice(-historyExchanges)
    .flat()
    .map(({ role, content }) => ({ role, content: content.slice(0, historyMessageLength) }));
}

export function AiTutorPanel({ code, compact = false, errorOutput, judgeSummary = null, onClose, persistenceScope, problemId, programmingLanguage }: { code: string; /** Wide but short, on large screens: the panel docked under the editor. */ compact?: boolean; errorOutput: string; judgeSummary?: SanitizedJudgeSummary | null; onClose?: () => void; persistenceScope: string; problemId?: string; programmingLanguage: ProgrammingLanguage }) {
  const { user } = useAuth();
  const { language, t } = useLanguage();
  const [messages, setMessages] = useState<TutorMessage[]>([]);
  const [question, setQuestion] = useState("");
  const [mode, setMode] = useState<AiTutorMode>("guided");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [pendingDialog, setPendingDialog] = useState<"solution" | "clear" | null>(null);
  const [hydratedTutorStateKey, setHydratedTutorStateKey] = useState<string | null>(null);
  const [quota, setQuota] = useState<AiQuota | null>(null);
  const [usingOwnKey, setUsingOwnKey] = useState(false);
  const abortRef = useRef<AbortController | null>(null);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const latestExchangeRef = useRef<HTMLDivElement | null>(null);
  const profileName = [user?.user_metadata.display_name, user?.user_metadata.username]
    .find((value): value is string => typeof value === "string" && Boolean(value.trim()))
    ?.trim();
  const emailName = user?.email?.split("@", 1)[0]?.trim();
  const learnerName = profileName || emailName || null;
  const greeting = learnerName
    ? t("tutorGreetingNamed").replace("{name}", learnerName)
    : t("tutorGreeting");
  const tutorStateKey = pageStateKey(`ai-tutor:${persistenceScope}`, user?.id);
  const exchanges = toExchanges(messages);
  const latestExchangeId = exchanges.at(-1)?.[0].id;
  const freeQuota = user && quota?.platform_available ? quota : null;
  const quotaBadge = !freeQuota
    ? null
    : usingOwnKey
      ? t("aiUsingOwnKey")
      : freeQuota.remaining > 0
        ? t("aiQuotaLeft", { count: freeQuota.remaining })
        : t("aiQuotaUsedUp");

  const refreshQuota = useCallback(() => {
    void getAiQuota().then(setQuota);
  }, []);

  useEffect(() => {
    if (user?.id) refreshQuota();
  }, [refreshQuota, user?.id]);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      const restored = loadPageState(tutorStateKey, isTutorDraftState);
      if (restored) {
        setMessages(restored.messages);
        setQuestion(restored.question);
        setMode(restored.mode ?? "guided");
      }
      setHydratedTutorStateKey(tutorStateKey);
    }, 0);
    return () => window.clearTimeout(timer);
  }, [tutorStateKey]);

  useEffect(() => {
    if (hydratedTutorStateKey === tutorStateKey) savePageState(tutorStateKey, { messages, question, mode });
  }, [hydratedTutorStateKey, messages, mode, question, tutorStateKey]);

  // Only a new exchange moves the view, to its beginning. Streaming never does,
  // so the reply is read from the top and scrolling back up is left alone.
  useEffect(() => {
    const container = scrollRef.current;
    const latest = latestExchangeRef.current;
    if (!container || !latest) return;
    container.scrollTo({ top: latest.offsetTop - 16, behavior: "smooth" });
  }, [latestExchangeId]);

  useEffect(() => () => abortRef.current?.abort(), []);

  const labels: Record<AiTutorAction, { title: string; detail: string }> = {
    analyze: { title: t("analyzeCode"), detail: t("analyzeCodeDetail") },
    explain_error: { title: t("explainError"), detail: t("explainErrorDetail") },
    hint: { title: t("giveHint"), detail: t("giveHintDetail") },
    common_errors: { title: t("analyzeCommonErrors"), detail: t("useScoreAndGroupResults") },
    test_strategy: { title: t("suggestTestStrategy"), detail: t("usesPublicProblemContentOnly") },
    ask: { title: t("askAi"), detail: "" },
  };
  const modeLabels: Record<AiTutorMode, { title: string; detail: string }> = {
    guided: { title: t("modeGuided"), detail: t("modeGuidedDetail") },
    explain: { title: t("modeExplain"), detail: t("modeExplainDetail") },
    solution: { title: t("modeSolution"), detail: t("modeSolutionDetail") },
  };
  const fileName = programmingLanguage === "python" ? "main.py" : "main.cpp";

  const send = async (action: AiTutorAction, customQuestion = "") => {
    if (busy || (action === "ask" && !customQuestion.trim())) return;
    const history = toHistory(messages);
    const assistantId = messageId();
    const controller = new AbortController();
    abortRef.current = controller;
    setBusy(true);
    setError(null);
    setMessages((current) => [
      ...current,
      {
        id: messageId(),
        role: "user",
        content: action === "ask" ? customQuestion.trim() : labels[action].title,
      },
      { id: assistantId, role: "assistant", content: "" },
    ]);
    if (action === "ask") setQuestion("");

    const timeout = window.setTimeout(() => controller.abort(), 90_000);
    let received = false;
    let quotaReported = false;
    try {
      await streamAiTutor(
        {
          action,
          code,
          errorOutput,
          question: customQuestion.trim(),
          language,
          programmingLanguage,
          judgeSummary,
          mode,
          history,
          problemId,
        },
        (chunk) => {
          received = true;
          setMessages((current) => current.map((message) =>
            message.id === assistantId
              ? { ...message, content: message.content + chunk }
              : message,
          ));
        },
        controller.signal,
        (info) => {
          quotaReported = true;
          setUsingOwnKey(info.keySource === "user");
          setQuota((current) => current && { ...current, remaining: info.remaining });
        },
      );
    } catch (requestError) {
      const stopped = requestError instanceof Error && requestError.name === "AbortError";
      const message = stopped
        ? (t("thisResponseWasStopped"))
        : requestError instanceof AiTutorSignInRequiredError
          ? t("signInToUseAiTutor")
          : requestError instanceof AiTutorQuotaError
            ? t(quotaMessages[requestError.code])
          : requestError instanceof Error
            ? requestError.message
            : (t("aiTutorIsTemporarilyUnavailable"));
      if (!received) {
        setMessages((current) => current.map((item) =>
          item.id === assistantId
            ? {
              ...item,
              content: message,
              failed: true,
              quotaExhausted: requestError instanceof AiTutorQuotaError && requestError.code !== "platform_busy",
            }
            : item,
        ));
      } else if (!stopped) {
        setError(message);
      }
    } finally {
      window.clearTimeout(timeout);
      if (abortRef.current === controller) abortRef.current = null;
      setBusy(false);
      // A stopped or refused request reports nothing, so ask what is left.
      if (!quotaReported && freeQuota) refreshQuota();
    }
  };

  // The settings page reopens its last section, so point it at the AI one first.
  const openOwnKeySettings = () => savePageState(pageStateKey("settings:section", user?.id), "ai");

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    void send("ask", question);
  };

  const chooseMode = (next: AiTutorMode) => {
    // On a practice problem the full answer is one request away, so ask first.
    if (next === "solution" && mode !== "solution" && problemId) setPendingDialog("solution");
    else setMode(next);
  };

  const confirmDialog = () => {
    if (pendingDialog === "solution") setMode("solution");
    if (pendingDialog === "clear") {
      setMessages([]);
      setError(null);
    }
    setPendingDialog(null);
  };

  return (
    <aside className="flex h-[70dvh] min-h-[520px] min-w-0 flex-col overflow-hidden bg-[#0b1018] lg:h-full lg:min-h-0">
      <div className="flex shrink-0 flex-wrap items-center border-b border-white/8">
        <div className="flex h-11 items-center gap-2 px-4">
          <span className="text-xs font-bold text-violet-300">AI</span>
          <h2 className="text-xs font-semibold text-slate-200">{t("aiTutor")}</h2>
          {quotaBadge ? (
            <span title={t("aiQuotaHint")} className="whitespace-nowrap rounded-full border border-white/10 px-2 py-0.5 text-[9px] text-slate-400">
              {quotaBadge}
            </span>
          ) : null}
        </div>
        {/* On its own row below the title, unless there is room beside it. */}
        <div className={`order-last flex w-full items-center justify-between gap-2 border-t border-white/8 px-3 py-1.5 ${compact ? "lg:order-none lg:w-auto lg:flex-1 lg:border-t-0" : ""}`}>
          <div role="group" aria-label={t("tutorMode")} className="flex rounded-lg border border-white/10 p-0.5">
            {modes.map((option) => (
              <button
                key={option}
                type="button"
                aria-pressed={mode === option}
                title={modeLabels[option].detail}
                onClick={() => chooseMode(option)}
                className={`rounded-md px-2.5 py-1 text-[10px] font-semibold transition-colors ${mode === option ? "bg-violet-400/15 text-violet-300" : "text-slate-500 hover:text-slate-300"}`}
              >
                {modeLabels[option].title}
              </button>
            ))}
          </div>
          {messages.length > 0 ? (
            <button type="button" disabled={busy} onClick={() => setPendingDialog("clear")} className="shrink-0 text-[10px] text-slate-500 hover:text-slate-300 disabled:cursor-wait disabled:opacity-50">
              {t("clearChat")}
            </button>
          ) : null}
        </div>
        {onClose ? (
          <button
            type="button"
            onClick={onClose}
            aria-label={t("closeAiTutor")}
            title={t("closeAiTutor")}
            className="ml-auto mr-4 grid size-9 shrink-0 place-items-center rounded-lg border border-white/20 bg-slate-800/80 text-xl font-medium leading-none text-white shadow-sm transition-colors hover:border-rose-300/40 hover:bg-rose-300/15 hover:text-rose-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-cyan-300/70"
          >
            <span aria-hidden="true">×</span>
          </button>
        ) : null}
      </div>

      <div ref={scrollRef} className="relative min-h-0 flex-1 overflow-y-auto p-4 [container-type:size]" aria-live="polite">
        {messages.length === 0 ? (
          <div className="rounded-2xl rounded-tl-md border border-white/8 bg-white/[0.035] p-4">
            <p className="text-xs leading-5 text-slate-300">{greeting}</p>
            <p className="mt-2 text-[10px] leading-4 text-slate-500">{t("aiDataNotice")}</p>
          </div>
        ) : (
          <div className="space-y-3">
            {exchanges.map((exchange, index) => {
              const latest = index === exchanges.length - 1;
              return (
                // The latest exchange fills the view so its start can be scrolled to the top.
                <div key={exchange[0].id} ref={latest ? latestExchangeRef : undefined} className={`space-y-3 ${latest ? "min-h-[100cqh]" : ""}`}>
                  {exchange.map((message) => message.role === "user" ? (
                    <div key={message.id} className="ml-7 max-h-[clamp(3rem,40cqh,8rem)] overflow-y-auto whitespace-pre-wrap break-words rounded-2xl rounded-tr-md border border-cyan-400/10 bg-cyan-400/[0.04] p-3 text-xs leading-5 text-slate-300">
                      {message.content}
                    </div>
                  ) : (
                    <div key={message.id} className={`mr-3 rounded-2xl rounded-tl-md border border-white/8 bg-white/[0.035] p-3 text-xs leading-5 ${message.failed ? "text-rose-300" : "text-slate-300"}`}>
                      {message.content
                        ? <AiMessage content={message.content} />
                        : busy && latest ? t("thinking") : t("thisResponseWasStopped")}
                      {message.quotaExhausted ? (
                        <Link href={sectionPaths.settings} onClick={openOwnKeySettings} className="mt-2 inline-block font-semibold text-cyan-300 hover:text-cyan-200">
                          {t("aiConnectOwnKey")} →
                        </Link>
                      ) : null}
                      {message.content && !message.failed ? (
                        <p className="mt-2 text-[9px] text-slate-500">{t("aiGeneratedNotice")}</p>
                      ) : null}
                    </div>
                  ))}
                </div>
              );
            })}
          </div>
        )}
      </div>

      <div className={`shrink-0 border-t border-white/8 p-3 ${compact ? "lg:p-2" : ""}`}>
        {error ? <p className="mb-2 text-[11px] leading-5 text-rose-400" role="alert">{error}</p> : null}
        <div role="group" aria-label={t("quickActions")} className="mb-2 flex flex-wrap gap-1.5">
          {actions.map((action) => (
            <button
              key={action}
              type="button"
              disabled={busy}
              title={labels[action].detail}
              onClick={() => void send(action)}
              className="rounded-full border border-white/10 bg-white/[0.025] px-2.5 py-1 text-[10px] font-medium text-slate-300 transition-colors hover:border-cyan-400/20 hover:bg-cyan-400/[0.04] disabled:cursor-wait disabled:opacity-50"
            >
              {labels[action].title}
            </button>
          ))}
        </div>
        <p className={`mb-1.5 truncate px-1 text-[10px] text-slate-500 ${compact ? "lg:hidden" : ""}`}>
          {t(problemId ? "attachedContextWithProblem" : "attachedContext").replace("{file}", fileName)}
        </p>
        <form onSubmit={submit} className="flex items-end gap-2 rounded-xl border border-white/10 bg-white/[0.035] p-2 pl-3 focus-within:border-violet-400/30">
          <textarea
            value={question}
            onChange={(event) => setQuestion(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.shiftKey) {
                event.preventDefault();
                if (question.trim()) void send("ask", question);
              }
            }}
            rows={1}
            maxLength={2000}
            disabled={busy}
            placeholder={t("askCode")}
            aria-label={t("askCode")}
            className="max-h-28 min-h-7 flex-1 resize-none bg-transparent py-1 text-[11px] text-slate-300 outline-none placeholder:text-slate-600 disabled:cursor-wait"
          />
          {busy ? (
            <button
              type="button"
              onClick={() => abortRef.current?.abort()}
              className="h-8 shrink-0 rounded-lg border border-rose-400/25 px-2 text-[10px] font-semibold text-rose-300"
            >
              {t("stop")}
            </button>
          ) : (
            <button
              type="submit"
              disabled={!question.trim()}
              className="grid size-8 shrink-0 place-items-center rounded-lg bg-violet-400 text-sm font-bold text-slate-950 disabled:cursor-default disabled:opacity-40"
              aria-label={t("sendMessage")}
            >
              ↑
            </button>
          )}
        </form>
        <p className={`mt-1.5 px-1 text-[9px] text-slate-700 ${compact ? "lg:hidden" : ""}`}>
          {t("enterToSendShiftEnter")}
        </p>
      </div>

      <ConfirmDialog
        open={pendingDialog !== null}
        title={pendingDialog === "clear" ? t("clearChat") : t("solutionModeTitle")}
        description={pendingDialog === "clear" ? t("clearChatDescription") : t("solutionModeDescription")}
        confirmLabel={pendingDialog === "clear" ? t("clearChat") : t("useSolutionMode")}
        cancelLabel={t("cancel")}
        closeLabel={t("close")}
        tone={pendingDialog === "clear" ? "danger" : "default"}
        onClose={() => setPendingDialog(null)}
        onConfirm={confirmDialog}
      />
    </aside>
  );
}
