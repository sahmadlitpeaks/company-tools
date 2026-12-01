import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";

const user = {
  id: "member-1",
  email: "member@example.com",
  display_name: "Teams Member",
  is_active: true,
  is_admin: false,
  role: "member",
  status: "active",
  effective_permissions: ["teams_assistant"],
  managed_company_ids: [],
  created_at: "2026-01-01T00:00:00Z",
};

async function mockShell(page: Page, teamsStatus: Record<string, unknown>) {
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (!path.startsWith("/api/")) return route.continue();
    if (path === "/api/auth/me") return route.fulfill({ json: user });
    if (path === "/api/settings/public") return route.fulfill({ json: { platform_name: "Company Tools" } });
    if (path === "/api/notifications/unread-count") return route.fulfill({ json: { count: 0 } });
    if (path === "/api/companies" || path === "/api/notifications") return route.fulfill({ json: [] });
    if (path === "/api/teams/chats") return route.fulfill({ json: [] });
    if (path === "/api/teams/status") return route.fulfill({ json: teamsStatus });
    return route.fulfill({ json: {} });
  });
}

test("shows the personal connection state and v1 privacy boundary", async ({ page }) => {
  await mockShell(page, {
    enabled: true, configured: true, connected: false, ai_configured: true, missing: [],
  });
  await page.goto("/teams");
  await expect(page.getByRole("heading", { name: "Microsoft Teams Personal Assistant" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Connect Microsoft Teams" })).toHaveAttribute(
    "href", "/api/teams/connect?return_to=%2Fteams",
  );
  expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBeTruthy();
});

test("shows setup and Microsoft access errors without leaking message content", async ({ page }) => {
  await mockShell(page, {
    enabled: true, configured: true, connected: true, ai_configured: true, missing: [],
  });
  await page.route("**/api/teams/chats", (route) => route.fulfill({
    status: 403,
    json: { detail: "teams_consent_or_access_denied" },
  }));
  await page.goto("/teams");
  await expect(page.getByText("Attachment analysis is optional")).toBeVisible();
  await expect(page.getByText(/Microsoft denied this request/)).toBeVisible();
  await expect(page.getByText("private message body")).toHaveCount(0);
});

test("asks only the selected chat and keeps answers in the active page session", async ({ page }) => {
  await mockShell(page, {
    enabled: true, configured: true, connected: true, ai_configured: true, missing: [],
  });
  await page.route("**/api/teams/chats", (route) => route.fulfill({
    json: [{
      id: "authorized-chat", topic: "Project Alpha", chat_type: "group",
      last_updated_at: "2026-11-20T10:00:00Z", participants: ["Alice", "Bob"],
    }],
  }));
  await page.route("**/api/teams/assistant/summary", async (route) => {
    expect(route.request().postDataJSON()).toMatchObject({
      source_type: "chat", chat_id: "authorized-chat", question: "What are the action items?",
    });
    await route.fulfill({ json: {
      answer: "One action item was identified.", key_decisions: [], action_items: ["Follow up"],
      participants: ["Alice"], important_dates: [], citations: [], message_count: 3,
      attachments_not_included: 0,
    } });
  });

  await page.goto("/teams");
  await expect(page.getByRole("button", { name: 'Find messages containing "invoice".' })).toBeVisible();
  await page.getByLabel("Question").fill("What are the action items?");
  await page.getByRole("button", { name: "Ask Teams Assistant" }).click();
  await expect(page.getByRole("heading", { name: "Teams Assistant conversation" })).toBeVisible();
  await expect(page.getByText("One action item was identified.")).toBeVisible();
  await expect(page.getByText("private message body")).toHaveCount(0);
});

test("keeps attachment OCR opt-in by default without a visual AI control", async ({ page }) => {
  await mockShell(page, {
    enabled: true, configured: true, connected: true, ai_configured: true,
    attachments_enabled: true, missing: [],
  });
  await page.route("**/api/teams/chats", (route) => route.fulfill({
    json: [{
      id: "authorized-chat", topic: "Project Alpha", chat_type: "group",
      last_updated_at: "2026-11-20T10:00:00Z", participants: ["Alice"],
    }],
  }));
  await page.route("**/api/teams/attachments**", async (route) => {
    expect(new URL(route.request().url()).searchParams.get("chat_id")).toBe("authorized-chat");
    await route.fulfill({ json: {
      maximum_selectable_files: 3,
      attachments: [{
        selection_id: "safe-selection", file_name: "contract.pdf", file_type: "pdf",
        size_bytes: 1024, message_date: "2026-11-20T10:00:00Z", message_sender: "Alice",
        source_kind: "file_attachment",
      }],
    } });
  });
  await page.route("**/api/teams/assistant/summary", async (route) => {
    expect(route.request().postDataJSON()).toMatchObject({
      include_attachments: true, attachment_selection_ids: ["safe-selection"],
    });
    expect(route.request().postDataJSON()).not.toHaveProperty("analyse_visuals");
    await route.fulfill({ json: {
      answer: "Authorized", key_decisions: [], action_items: [], participants: [],
      important_dates: [], citations: [], message_count: 1, attachments_not_included: 0,
      included_attachments: [], skipped_attachments: [],
    } });
  });

  await page.goto("/teams");
  const attachmentToggle = page.getByRole("checkbox", { name: "Include supported attachments" });
  await expect(attachmentToggle).not.toBeChecked();
  await expect(page.getByText("Analyse charts, diagrams, and screenshots visually")).toHaveCount(0);
  await attachmentToggle.check();
  await expect(page.getByText(/screenshots pasted directly into Teams messages/)).toBeVisible();
  await page.getByRole("button", { name: "Find attachments" }).click();
  await page.getByRole("checkbox", { name: "contract.pdf" }).check();
  await page.getByLabel("Question").fill("Summarize the files.");
  await page.getByRole("button", { name: "Ask Teams Assistant" }).click();
  await expect(page.getByText("Authorized", { exact: true })).toBeVisible();
});

test("lists merged Teams through the Team then Channel flow and shows safe empty states", async ({ page }) => {
  await mockShell(page, {
    enabled: true, configured: true, connected: true, ai_configured: true, missing: [],
  });
  await page.route("**/api/teams/teams", (route) => route.fulfill({
    json: [
      { id: "direct-team", display_name: "Testing Environment", description: "" },
      { id: "associated-team", display_name: "LP - Development", description: "" },
    ],
  }));
  await page.route("**/api/teams/teams/direct-team/channels", (route) => route.fulfill({ json: [] }));

  await page.goto("/teams");
  await page.getByRole("button", { name: "Teams channels" }).click();
  const teamSelect = page.getByRole("combobox", { name: "Team" });
  await expect(teamSelect).toBeVisible();
  await expect(page.locator('label[for="teams-channel"]')).toHaveText("Channel");
  await expect(teamSelect).toContainText("Testing Environment");
  await teamSelect.click();
  await expect(page.getByText("LP - Development", { exact: true })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByText("No channels available", { exact: true })).toBeVisible();
});

test("shows an empty Team state without revealing organisation data", async ({ page }) => {
  await mockShell(page, {
    enabled: true, configured: true, connected: true, ai_configured: true, missing: [],
  });
  await page.route("**/api/teams/teams", (route) => route.fulfill({ json: [] }));

  await page.goto("/teams");
  await page.getByRole("button", { name: "Teams channels" }).click();
  await expect(page.getByText("No Teams available", { exact: true })).toBeVisible();
  await expect(page.getByText("tenant-wide Team directory")).toHaveCount(0);
});

test("shows the administrator configuration block", async ({ page }) => {
  await mockShell(page, {
    enabled: false,
    configured: false,
    connected: false,
    ai_configured: false,
    missing: [],
  });
  await page.goto("/teams");
  await expect(page.getByText("Teams setup required", { exact: true })).toBeVisible();
  // Non-admin API responses intentionally do not reveal which secret is absent.
  await expect(page.getByText("TEAMS_CLIENT_SECRET")).toHaveCount(0);
});
