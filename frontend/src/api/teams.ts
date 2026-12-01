export type TeamsStatus = {
  enabled: boolean;
  configured: boolean;
  connected: boolean;
  ai_configured: boolean;
  attachments_enabled: boolean;
  missing: string[];
};

export type TeamsChat = {
  id: string;
  topic: string | null;
  chat_type: string;
  last_updated_at: string | null;
  participants: string[];
};

export type TeamsTeam = {
  id: string;
  display_name: string;
  description: string;
};

export type TeamsChannel = {
  id: string;
  display_name: string;
  description: string;
  membership_type: string;
};

export type TeamsCitation = {
  message_id: string;
  sender: string;
  created_at: string;
  web_url: string | null;
};

export type TeamsAttachmentResult = {
  file_name: string;
  message_id?: string;
  status: "included" | "skipped";
  method?: string;
  reason?: string;
  web_url?: string | null;
};

export type TeamsAttachmentCandidate = {
  selection_id: string;
  file_name: string;
  file_type: "pdf" | "docx" | "image";
  size_bytes: number | null;
  message_date: string;
  message_sender: string;
  source_kind: "file_attachment" | "pasted_teams_image";
};

export type TeamsAttachmentCandidates = {
  attachments: TeamsAttachmentCandidate[];
  maximum_selectable_files: number;
};

export type TeamsSummary = {
  answer: string;
  key_decisions: string[];
  action_items: string[];
  participants: string[];
  important_dates: string[];
  citations: TeamsCitation[];
  message_count: number;
  attachments_not_included: number;
  included_attachments: TeamsAttachmentResult[];
  skipped_attachments: TeamsAttachmentResult[];
};

export function readableTeamsError(value: string): string {
  const errors: Record<string, string> = {
    teams_disabled: "The Teams Assistant is disabled.",
    teams_not_configured: "The Teams Assistant needs administrator configuration.",
    teams_connection_required: "Connect your Microsoft Teams account to continue.",
    teams_connection_expired: "Your Microsoft connection expired. Disconnect and connect it again.",
    teams_consent_required: "Microsoft permission is missing. Reconnect after an administrator grants consent.",
    teams_consent_or_access_denied: "Microsoft denied this request. Check consent and your access to the selected conversation.",
    teams_account_mismatch: "The Microsoft account does not match your Company Tools account.",
    teams_resource_not_accessible: "You no longer have access to that Teams conversation.",
    teams_no_messages: "No readable text messages were found in the selected date range.",
    teams_ai_not_configured: "The Teams AI model is not configured.",
    teams_ai_rate_limited: "The AI service is busy. Try again shortly.",
    teams_ai_auth_error: "The AI service credentials need administrator attention.",
    teams_ai_provider_error: "The AI service could not complete this request.",
    teams_connection_state_invalid: "The Microsoft sign-in session expired. Start a fresh connection.",
    teams_connection_failed: "Microsoft sign-in could not be completed. Start a fresh connection.",
    teams_connection_save_failed: "The Microsoft connection could not be saved.",
    teams_graph_throttled: "Microsoft Teams is temporarily limiting requests. Try again shortly.",
    teams_graph_invalid_request: "Microsoft Teams rejected this request format. Please try again; contact an administrator if it continues.",
    teams_graph_request_failed: "Microsoft Teams could not complete this request. Please try again shortly.",
    teams_graph_unavailable: "Microsoft Teams is temporarily unavailable.",
    teams_attachments_disabled: "Attachment analysis is disabled by the administrator.",
    teams_attachment_consent_required: "Microsoft file permission is missing. Reconnect after an administrator approves the required permission.",
    teams_attachment_not_accessible: "You no longer have access to one of the selected files.",
    teams_attachment_selection_required: "Select at least one attachment before asking about files.",
    teams_attachment_selection_invalid: "Your attachment selection expired or no longer matches this conversation. Find attachments again.",
    teams_attachment_limit_exceeded: "Too many attachments were selected for one question.",
  };
  return errors[value] ?? value.replace(/_/g, " ");
}
