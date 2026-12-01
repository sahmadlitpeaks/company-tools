import { useMemo, useState, type FormEvent } from "react";
import { ExternalLink, LogOut, MessageSquareText, Paperclip, ShieldCheck, Sparkles } from "lucide-react";
import { useSearchParams } from "react-router-dom";

import { api } from "@/api/client";
import {
  readableTeamsError,
  type TeamsAttachmentCandidate,
  type TeamsAttachmentCandidates,
  type TeamsChannel,
  type TeamsChat,
  type TeamsStatus,
  type TeamsSummary,
  type TeamsTeam,
} from "@/api/teams";
import { ErrorState, Loading, PageHead } from "@/components/ui";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import {
  AlertDialog,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import { Empty, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from "@/components/ui/empty";
import { Field, FieldDescription, FieldGroup, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectGroup, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { useFetch } from "@/hooks/useApi";

type SourceType = "chat" | "channel";
type AssistantTurn = { id: string; question: string; result: TeamsSummary };

const SUGGESTED_QUESTIONS = [
  "Summarize the important updates, decisions, and action items from the last 7 days.",
  "What are the action items and who owns them?",
  "Find messages containing \"invoice\".",
  "What was Ahmed's latest message?",
];

function dateInputValue(daysFromToday: number): string {
  const date = new Date();
  date.setDate(date.getDate() + daysFromToday);
  const local = new Date(date.getTime() - date.getTimezoneOffset() * 60_000);
  return local.toISOString().slice(0, 10);
}

function chatLabel(chat: TeamsChat): string {
  if (chat.topic?.trim()) return chat.topic;
  if (chat.participants.length) return chat.participants.join(", ");
  return chat.chat_type === "oneOnOne" ? "One-to-one chat" : "Teams chat";
}

function fileSizeLabel(bytes: number | null): string {
  if (bytes === null) return "Size verified before reading";
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.ceil(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function ResultList({ title, items }: { title: string; items: string[] }) {
  const uniqueItems = [...new Set(items)];
  return (
    <section className="space-y-2">
      <h3 className="text-sm font-medium">{title}</h3>
      {uniqueItems.length ? (
        <ul className="list-disc space-y-1 pl-5 text-sm text-muted-foreground">
          {uniqueItems.map((item) => <li key={`${title}-${item}`}>{item}</li>)}
        </ul>
      ) : <p className="text-sm text-muted-foreground">None identified.</p>}
    </section>
  );
}

function AttachmentList({
  title,
  attachments,
}: {
  title: string;
  attachments: TeamsSummary["included_attachments"];
}) {
  if (!attachments.length) return null;
  return (
    <section className="space-y-2">
      <h3 className="text-sm font-medium">{title}</h3>
      <ul className="space-y-2 text-sm text-muted-foreground">
        {attachments.map((attachment) => (
          <li key={`${attachment.file_name}-${attachment.message_id ?? attachment.reason}`}>
            <span>{attachment.file_name}</span>
            {attachment.method && <span> · {attachment.method.replace(/_/g, " ")}</span>}
            {attachment.reason && <span> · {attachment.reason.replace(/_/g, " ")}</span>}
            {attachment.web_url && (
              <Button className="ml-2" variant="link" size="sm" render={
                <a href={attachment.web_url} target="_blank" rel="noreferrer">
                  Open file <ExternalLink data-icon="inline-end" />
                </a>
              } />
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}

export function TeamsAssistantResult({ summary }: { summary: TeamsSummary }) {
  return (
    <CardContent className="space-y-6">
      <p className="whitespace-pre-wrap text-sm leading-6">{summary.answer}</p>
      <div className="grid gap-6 md:grid-cols-2">
        <ResultList title="Key decisions" items={summary.key_decisions} />
        <ResultList title="Action items" items={summary.action_items} />
        <ResultList title="Participants" items={summary.participants} />
        <ResultList title="Important dates" items={summary.important_dates} />
      </div>
      <section className="space-y-2">
        <h3 className="text-sm font-medium">Message references</h3>
        {summary.citations.length ? (
          <ul className="space-y-2">
            {summary.citations.map((citation) => (
              <li key={citation.message_id} className="text-sm text-muted-foreground">
                {citation.sender} · {new Date(citation.created_at).toLocaleString()}
                {citation.web_url && (
                  <Button className="ml-2" variant="link" size="sm" render={
                    <a href={citation.web_url} target="_blank" rel="noreferrer">
                      Open in Teams <ExternalLink data-icon="inline-end" />
                    </a>
                  } />
                )}
              </li>
            ))}
          </ul>
        ) : <p className="text-sm text-muted-foreground">No direct message links were returned.</p>}
      </section>
      {summary.attachments_not_included > 0 && (
        <Alert><Paperclip data-slot="alert-icon" /><AlertDescription>{summary.attachments_not_included} attachment or media item(s) were not included.</AlertDescription></Alert>
      )}
      <AttachmentList title="Included attachments" attachments={summary.included_attachments ?? []} />
      <AttachmentList title="Skipped attachments" attachments={summary.skipped_attachments ?? []} />
    </CardContent>
  );
}

export default function TeamsAssistantPage() {
  const [searchParams] = useSearchParams();
  const status = useFetch<TeamsStatus>("/api/teams/status", true);
  const [sourceType, setSourceType] = useState<SourceType>("chat");
  const [chatId, setChatId] = useState("");
  const [teamId, setTeamId] = useState("");
  const [channelId, setChannelId] = useState("");
  const [dateFrom, setDateFrom] = useState(() => dateInputValue(-6));
  const [dateTo, setDateTo] = useState(() => dateInputValue(0));
  const [question, setQuestion] = useState("");
  const [includeAttachments, setIncludeAttachments] = useState(false);
  const [attachmentCandidates, setAttachmentCandidates] = useState<TeamsAttachmentCandidate[] | null>(null);
  const [selectedAttachmentIds, setSelectedAttachmentIds] = useState<string[]>([]);
  const [attachmentLimit, setAttachmentLimit] = useState(0);
  const [loadingAttachments, setLoadingAttachments] = useState(false);
  const [turns, setTurns] = useState<AssistantTurn[]>([]);
  const [submitting, setSubmitting] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [disconnectOpen, setDisconnectOpen] = useState(false);

  const connected = Boolean(status.data?.connected);
  const chats = useFetch<TeamsChat[]>(connected && sourceType === "chat" ? "/api/teams/chats" : null, true);
  const teams = useFetch<TeamsTeam[]>(connected && sourceType === "channel" ? "/api/teams/teams" : null, true);
  const selectedChatId = chats.data?.some((item) => item.id === chatId)
    ? chatId
    : chats.data?.[0]?.id ?? "";
  const selectedTeamId = teams.data?.some((item) => item.id === teamId)
    ? teamId
    : teams.data?.[0]?.id ?? "";
  const channels = useFetch<TeamsChannel[]>(
    connected && sourceType === "channel" && selectedTeamId
      ? `/api/teams/teams/${encodeURIComponent(selectedTeamId)}/channels`
      : null,
    true,
  );

  const selectedChannelId = channels.data?.some((item) => item.id === channelId)
    ? channelId
    : channels.data?.[0]?.id ?? "";

  const callbackError = searchParams.get("teams_error");
  const sourceReady = sourceType === "chat" ? Boolean(selectedChatId) : Boolean(selectedTeamId && selectedChannelId);
  const selectedLabel = useMemo(() => {
    if (sourceType === "chat") {
      const selected = chats.data?.find((item) => item.id === selectedChatId);
      return selected ? chatLabel(selected) : "";
    }
    const team = teams.data?.find((item) => item.id === selectedTeamId)?.display_name;
    const channel = channels.data?.find((item) => item.id === selectedChannelId)?.display_name;
    return team && channel ? `${team} / ${channel}` : "";
  }, [sourceType, chats.data, selectedChatId, teams.data, selectedTeamId, channels.data, selectedChannelId]);

  function changeSource(value: SourceType) {
    setSourceType(value);
    setTurns([]);
    setActionError(null);
    setAttachmentCandidates(null);
    setSelectedAttachmentIds([]);
    setAttachmentLimit(0);
  }

  function clearAttachmentSelection() {
    setAttachmentCandidates(null);
    setSelectedAttachmentIds([]);
    setAttachmentLimit(0);
  }

  async function findAttachments() {
    if (!sourceReady || !includeAttachments) return;
    setLoadingAttachments(true);
    setActionError(null);
    setSelectedAttachmentIds([]);
    try {
      const params = new URLSearchParams({
        source_type: sourceType,
        ...(sourceType === "chat" ? { chat_id: selectedChatId } : { team_id: selectedTeamId, channel_id: selectedChannelId }),
        ...(dateFrom ? { date_from: dateFrom } : {}),
        ...(dateTo ? { date_to: dateTo } : {}),
      });
      const result = await api<TeamsAttachmentCandidates>(`/api/teams/attachments?${params.toString()}`);
      setAttachmentCandidates(result.attachments);
      setAttachmentLimit(result.maximum_selectable_files);
    } catch (error) {
      setAttachmentCandidates(null);
      setAttachmentLimit(0);
      setActionError(readableTeamsError(error instanceof Error ? error.message : "teams_graph_request_failed"));
    } finally {
      setLoadingAttachments(false);
    }
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!sourceReady || !question.trim()) return;
    if (includeAttachments && selectedAttachmentIds.length === 0) {
      setActionError(readableTeamsError("teams_attachment_selection_required"));
      return;
    }
    const questionToAsk = question.trim();
    setSubmitting(true);
    setActionError(null);
    try {
      const result = await api<TeamsSummary>("/api/teams/assistant/summary", {
        method: "POST",
        body: {
          source_type: sourceType,
          chat_id: sourceType === "chat" ? selectedChatId : null,
          team_id: sourceType === "channel" ? selectedTeamId : null,
          channel_id: sourceType === "channel" ? selectedChannelId : null,
          date_from: dateFrom || null,
          date_to: dateTo || null,
          question: questionToAsk,
          include_attachments: includeAttachments,
          attachment_selection_ids: includeAttachments ? selectedAttachmentIds : [],
        },
      });
      setTurns((current) => [
        ...current.slice(-9),
        { id: `${Date.now()}-${Math.random()}`, question: questionToAsk, result },
      ]);
      setQuestion("");
    } catch (error) {
      setActionError(readableTeamsError(error instanceof Error ? error.message : "teams_ai_provider_error"));
    } finally {
      setSubmitting(false);
    }
  }

  async function disconnect() {
    setSubmitting(true);
    setActionError(null);
    try {
      await api("/api/teams/connection", { method: "DELETE" });
      setDisconnectOpen(false);
      setTurns([]);
      await status.reload();
    } catch (error) {
      setActionError(readableTeamsError(error instanceof Error ? error.message : "teams_connection_failed"));
    } finally {
      setSubmitting(false);
    }
  }

  if (status.loading) return <Loading />;
  if (status.error || !status.data) return <ErrorState message={status.error} onRetry={status.reload} />;

  const state = status.data;
  return (
    <div className="min-w-0 space-y-6">
      <PageHead
        title="Microsoft Teams Personal Assistant"
        subtitle="Ask about text in chats and channels your connected Microsoft account can access."
        headingLevel={1}
        action={state.connected ? (
          <>
            <Badge variant="outline">Connected</Badge>
            <Button variant="outline" onClick={() => setDisconnectOpen(true)}>
              <LogOut data-icon="inline-start" /> Disconnect
            </Button>
          </>
        ) : undefined}
      />

      {callbackError && (
        <Alert variant="destructive" role="alert">
          <AlertTitle>Microsoft connection failed</AlertTitle>
          <AlertDescription>{readableTeamsError(callbackError)}</AlertDescription>
        </Alert>
      )}
      {searchParams.get("connected") === "1" && state.connected && (
        <Alert>
          <ShieldCheck data-slot="alert-icon" />
          <AlertTitle>Microsoft Teams connected</AlertTitle>
          <AlertDescription>This connection belongs only to your Company Tools user.</AlertDescription>
        </Alert>
      )}

      {!state.enabled || !state.configured ? (
        <Card>
          <CardHeader>
            <CardTitle>Teams setup required</CardTitle>
            <CardDescription>An administrator must enable and configure the delegated Teams integration.</CardDescription>
          </CardHeader>
          {state.missing.length > 0 && (
            <CardContent>
              <ul className="list-disc space-y-1 pl-5 text-sm text-muted-foreground">
                {state.missing.map((item) => <li key={item}>{item}</li>)}
              </ul>
            </CardContent>
          )}
        </Card>
      ) : !state.connected ? (
        <Card>
          <CardHeader>
            <CardTitle>Connect your Microsoft Teams account</CardTitle>
            <CardDescription>
              Sign in with your own work account. Microsoft permissions limit the assistant to conversations you can already access.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <Button render={
              <a href="/api/teams/connect?return_to=%2Fteams">
                <MessageSquareText data-icon="inline-start" /> Connect Microsoft Teams
              </a>
            } />
          </CardContent>
        </Card>
      ) : (
        <>
          <Alert>
            <Paperclip data-slot="alert-icon" />
            <AlertTitle>Attachment analysis is optional</AlertTitle>
            <AlertDescription>
              Only supported PDF, Word, and image files from the selected conversation and date range are processed when you opt in. Files and extracted text are not stored permanently.
            </AlertDescription>
          </Alert>

          <Card>
            <CardHeader>
              <CardTitle>Choose a conversation</CardTitle>
              <CardDescription>Only items returned for your connected Microsoft account are listed. Each question checks this selected conversation again.</CardDescription>
            </CardHeader>
            <CardContent>
              <form className="space-y-5" onSubmit={submit}>
                <ToggleGroup
                  aria-label="Conversation type"
                  variant="outline"
                  spacing={0}
                  value={[sourceType]}
                  onValueChange={(value) => value[0] && changeSource(value[0] as SourceType)}
                >
                  <ToggleGroupItem value="chat">Chats</ToggleGroupItem>
                  <ToggleGroupItem value="channel">Teams channels</ToggleGroupItem>
                </ToggleGroup>

                {sourceType === "chat" ? (
                  chats.loading ? <Loading /> : chats.error ? <ErrorState message={readableTeamsError(chats.error)} onRetry={chats.reload} /> : chats.data?.length ? (
                    <Field>
                      <FieldLabel htmlFor="teams-chat">Chat or group chat</FieldLabel>
                      <Select
                        items={chats.data.map((item) => ({ value: item.id, label: chatLabel(item) }))}
                        value={selectedChatId || null}
                        onValueChange={(value) => { setChatId(value ?? ""); setTurns([]); clearAttachmentSelection(); }}
                      >
                        <SelectTrigger id="teams-chat" className="w-full"><SelectValue /></SelectTrigger>
                        <SelectContent><SelectGroup>{chats.data.map((item) => <SelectItem key={item.id} value={item.id}>{chatLabel(item)}</SelectItem>)}</SelectGroup></SelectContent>
                      </Select>
                    </Field>
                  ) : (
                    <Empty className="border">
                      <EmptyHeader><EmptyMedia variant="icon"><MessageSquareText /></EmptyMedia><EmptyTitle>No chats available</EmptyTitle><EmptyDescription>Microsoft did not return an accessible chat for this account.</EmptyDescription></EmptyHeader>
                    </Empty>
                  )
                ) : (
                  <FieldGroup className="grid gap-4 md:grid-cols-2">
                    <Field>
                      <FieldLabel htmlFor="teams-team">Team</FieldLabel>
                      {teams.loading ? <Loading /> : teams.error ? <ErrorState message={readableTeamsError(teams.error)} onRetry={teams.reload} /> : teams.data?.length ? (
                        <Select
                          items={teams.data.map((item) => ({ value: item.id, label: item.display_name }))}
                          value={selectedTeamId || null}
                          onValueChange={(value) => { setTeamId(value ?? ""); setChannelId(""); setTurns([]); clearAttachmentSelection(); }}
                        >
                          <SelectTrigger id="teams-team" className="w-full"><SelectValue placeholder="Choose a team" /></SelectTrigger>
                          <SelectContent><SelectGroup>{teams.data.map((item) => <SelectItem key={item.id} value={item.id}>{item.display_name}</SelectItem>)}</SelectGroup></SelectContent>
                        </Select>
                      ) : (
                        <Empty className="border">
                          <EmptyHeader><EmptyMedia variant="icon"><MessageSquareText /></EmptyMedia><EmptyTitle>No Teams available</EmptyTitle><EmptyDescription>Microsoft did not return a Team available to this account.</EmptyDescription></EmptyHeader>
                        </Empty>
                      )}
                    </Field>
                    <Field>
                      <FieldLabel htmlFor="teams-channel">Channel</FieldLabel>
                      {channels.loading ? <Loading /> : channels.error ? <ErrorState message={readableTeamsError(channels.error)} onRetry={channels.reload} /> : channels.data?.length ? (
                        <Select
                          items={channels.data.map((item) => ({ value: item.id, label: item.display_name }))}
                          value={selectedChannelId || null}
                          onValueChange={(value) => { setChannelId(value ?? ""); setTurns([]); clearAttachmentSelection(); }}
                          disabled={!selectedTeamId}
                        >
                          <SelectTrigger id="teams-channel" className="w-full"><SelectValue placeholder="Choose a channel" /></SelectTrigger>
                          <SelectContent><SelectGroup>{channels.data.map((item) => <SelectItem key={item.id} value={item.id}>{item.display_name}</SelectItem>)}</SelectGroup></SelectContent>
                        </Select>
                      ) : selectedTeamId ? (
                        <Empty className="border">
                          <EmptyHeader><EmptyMedia variant="icon"><MessageSquareText /></EmptyMedia><EmptyTitle>No channels available</EmptyTitle><EmptyDescription>Microsoft did not return a channel available to this account for the selected Team.</EmptyDescription></EmptyHeader>
                        </Empty>
                      ) : null}
                    </Field>
                  </FieldGroup>
                )}

                <FieldGroup className="grid gap-4 sm:grid-cols-2">
                  <Field>
                    <FieldLabel htmlFor="teams-date-from">From date (optional)</FieldLabel>
                    <Input id="teams-date-from" type="date" value={dateFrom} onChange={(event) => { setDateFrom(event.target.value); clearAttachmentSelection(); }} />
                  </Field>
                  <Field>
                    <FieldLabel htmlFor="teams-date-to">To date (optional)</FieldLabel>
                    <Input id="teams-date-to" type="date" value={dateTo} onChange={(event) => { setDateTo(event.target.value); clearAttachmentSelection(); }} />
                  </Field>
                </FieldGroup>

                <FieldGroup>
                  <Field orientation="horizontal">
                    <Checkbox
                      id="teams-include-attachments"
                      checked={includeAttachments}
                      disabled={!state.attachments_enabled}
                      onCheckedChange={(checked) => {
                        const enabled = checked === true;
                        setIncludeAttachments(enabled);
                        if (!enabled) {
                          clearAttachmentSelection();
                        }
                      }}
                    />
                    <div className="grid gap-1.5">
                      <FieldLabel htmlFor="teams-include-attachments">Include supported attachments</FieldLabel>
                      <FieldDescription>Supported: PDF, Word (.docx), uploaded PNG/JPG/JPEG/WEBP files, and screenshots pasted directly into Teams messages. Videos, voice notes, recordings, Excel, PowerPoint, ZIP, and legacy Word files are not included.</FieldDescription>
                    </div>
                  </Field>
                  {!state.attachments_enabled && <FieldDescription>Attachment analysis is disabled by the administrator.</FieldDescription>}
                </FieldGroup>

                {includeAttachments && (
                  <FieldGroup>
                    <Field>
                      <FieldLabel>Choose attachments</FieldLabel>
                      <FieldDescription>
                        Find files from the selected conversation and date range, then select up to {attachmentLimit || "the configured limit"} files. The app re-checks Microsoft access before it reads any selection.
                      </FieldDescription>
                      <Button type="button" variant="outline" disabled={!sourceReady || loadingAttachments} onClick={() => void findAttachments()}>
                        <Paperclip data-icon="inline-start" /> {loadingAttachments ? "Finding attachments…" : "Find attachments"}
                      </Button>
                    </Field>
                    {attachmentCandidates !== null && (attachmentCandidates.length ? (
                      <FieldGroup aria-live="polite">
                        <FieldDescription>{selectedAttachmentIds.length} of {attachmentLimit} files selected</FieldDescription>
                        {attachmentCandidates.map((attachment) => {
                          const checked = selectedAttachmentIds.includes(attachment.selection_id);
                          const limitReached = !checked && selectedAttachmentIds.length >= attachmentLimit;
                          return (
                            <Field key={attachment.selection_id} orientation="horizontal">
                              <Checkbox
                                id={`teams-attachment-${attachment.selection_id}`}
                                checked={checked}
                                disabled={limitReached || submitting}
                                onCheckedChange={(value) => setSelectedAttachmentIds((current) => {
                                  if (value === true) return [...current, attachment.selection_id];
                                  return current.filter((id) => id !== attachment.selection_id);
                                })}
                              />
                              <div className="grid gap-1.5">
                                <FieldLabel htmlFor={`teams-attachment-${attachment.selection_id}`}>{attachment.file_name}</FieldLabel>
                                <FieldDescription>{attachment.file_type.toUpperCase()} · {fileSizeLabel(attachment.size_bytes)} · {attachment.message_sender} · {new Date(attachment.message_date).toLocaleDateString()}</FieldDescription>
                              </div>
                            </Field>
                          );
                        })}
                      </FieldGroup>
                    ) : (
                      <Empty className="border">
                        <EmptyHeader><EmptyMedia variant="icon"><Paperclip /></EmptyMedia><EmptyTitle>No supported attachments found</EmptyTitle><EmptyDescription>No PDF, DOCX, supported image file, or pasted screenshot was found for this conversation and date range.</EmptyDescription></EmptyHeader>
                      </Empty>
                    ))}
                  </FieldGroup>
                )}

                <Field>
                  <FieldLabel>Try a question</FieldLabel>
                  <div className="flex flex-wrap gap-2">
                    {SUGGESTED_QUESTIONS.map((suggestion) => (
                      <Button key={suggestion} type="button" variant="outline" size="sm" onClick={() => setQuestion(suggestion)}>
                        {suggestion}
                      </Button>
                    ))}
                  </div>
                </Field>

                <Field>
                  <FieldLabel htmlFor="teams-question">Question</FieldLabel>
                  <Textarea id="teams-question" rows={4} maxLength={2000} value={question} placeholder="Ask about the selected chat or channel…" onChange={(event) => setQuestion(event.target.value)} />
                  <FieldDescription>The selected authorized text is sent to the configured AI model only for this request. This page keeps answers only until you change the conversation or leave the page.</FieldDescription>
                </Field>

                {actionError && <Alert variant="destructive" role="alert"><AlertDescription>{actionError}</AlertDescription></Alert>}
                <Button type="submit" disabled={!sourceReady || !question.trim() || submitting || !state.ai_configured}>
                  <Sparkles data-icon="inline-start" /> {submitting ? "Reading Teams…" : "Ask Teams Assistant"}
                </Button>
                {!state.ai_configured && <p className="text-xs text-muted-foreground">An administrator must configure the Teams AI model before summaries can run.</p>}
              </form>
            </CardContent>
          </Card>

          {turns.length > 0 && (
            <section className="space-y-4" aria-label="Teams Assistant conversation">
              <h2 className="text-lg font-semibold">Teams Assistant conversation</h2>
              {turns.map((turn) => (
                <Card key={turn.id}>
                  <CardHeader>
                    <CardTitle>{selectedLabel || "Teams answer"}</CardTitle>
                    <CardDescription>You asked: {turn.question} · {turn.result.message_count} authorized text messages used.</CardDescription>
                  </CardHeader>
              <CardContent className="space-y-6">
                <p className="whitespace-pre-wrap text-sm leading-6">{turn.result.answer}</p>
                <div className="grid gap-6 md:grid-cols-2">
                  <ResultList title="Key decisions" items={turn.result.key_decisions} />
                  <ResultList title="Action items" items={turn.result.action_items} />
                  <ResultList title="Participants" items={turn.result.participants} />
                  <ResultList title="Important dates" items={turn.result.important_dates} />
                </div>
                <section className="space-y-2">
                  <h3 className="text-sm font-medium">Message references</h3>
                  {turn.result.citations.length ? (
                    <ul className="space-y-2">
                      {turn.result.citations.map((citation) => (
                        <li key={citation.message_id} className="text-sm text-muted-foreground">
                          {citation.sender} · {new Date(citation.created_at).toLocaleString()}
                          {citation.web_url && (
                            <Button className="ml-2" variant="link" size="sm" render={
                              <a href={citation.web_url} target="_blank" rel="noreferrer">
                                Open in Teams <ExternalLink data-icon="inline-end" />
                              </a>
                            } />
                          )}
                        </li>
                      ))}
                    </ul>
                  ) : <p className="text-sm text-muted-foreground">No direct message links were returned.</p>}
                </section>
                {turn.result.attachments_not_included > 0 && (
                  <Alert><Paperclip data-slot="alert-icon" /><AlertDescription>{turn.result.attachments_not_included} attachment or media item(s) were not included.</AlertDescription></Alert>
                )}
                <AttachmentList title="Included attachments" attachments={turn.result.included_attachments ?? []} />
                <AttachmentList title="Skipped attachments" attachments={turn.result.skipped_attachments ?? []} />
              </CardContent>
                </Card>
              ))}
            </section>
          )}
        </>
      )}

      <AlertDialog open={disconnectOpen} onOpenChange={(open) => !submitting && setDisconnectOpen(open)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Disconnect Microsoft Teams?</AlertDialogTitle>
            <AlertDialogDescription>The encrypted tokens saved for your Company Tools user will be deleted. You can connect again later.</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <Button variant="outline" disabled={submitting} onClick={() => setDisconnectOpen(false)}>Cancel</Button>
            <Button variant="destructive" disabled={submitting} onClick={() => void disconnect()}>Disconnect</Button>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}
