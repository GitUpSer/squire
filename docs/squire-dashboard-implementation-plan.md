# Squire dashboard and connected services

**Status** — Proposed implementation plan, December 3, 2026.

Every customer gets a permanent Squire dashboard where they can connect services, choose what their private agent may do, approve individual actions, see the outcome, and withdraw access. Gmail, Google Calendar, and GitHub use provider-hosted sign-in and consent. An optional advanced credential form supports customers who already have access tokens, API keys, or other service secrets. Chat can link to the relevant screen.

The pilot account and approval components referenced below are on [pilot PR #6](https://github.com/GitUpSer/squire/pull/6). Before implementation, confirm which components have landed on the target branch.

## Customer accounts and dashboard

Extend the [pilot web app](https://github.com/GitUpSer/squire/blob/71a2259e09d8167930fbf795a938bd42667fc42f/apps/pilot-web/README.md), its email-code sign-in, and the existing [account-to-tenant mapping](https://github.com/GitUpSer/squire/blob/71a2259e09d8167930fbf795a938bd42667fc42f/apps/control-api/src/control_api/pilot_models.py). Add **Sign in** to the marketing site and a permanent dashboard route on the customer web app. Update the web proxy's route allowlist for the dashboard and provider callbacks.

Create the account during onboarding and preserve existing account links. Give customers with an unlinked agent a one-time invitation tied to verified ownership. A customer may use different identities for Squire, Google, and GitHub. Keep account management available during provisioning and after trial expiry. Show a setup-pending state until the tenant can safely receive credentials. Agent execution remains subject to its entitlement.

| Dashboard view | Customer experience |
| --- | --- |
| Connected services | See the provider identity, selected resources, granted capabilities, and connection status. Connect, change permissions, reconnect, or disconnect. An **Advanced credentials** entry opens manual setup. |
| Approvals | Inspect the proposed action, approve it once, or decline. Extend the [existing approvals panel](https://github.com/GitUpSer/squire/blob/71a2259e09d8167930fbf795a938bd42667fc42f/apps/pilot-web/site/app.js) with structured previews. |
| Activity | See when an action ran, which permission allowed it, its outcome, and a link to the provider record when available. Keep sensitive previews tenant-local and redact credentials throughout. |

## Action permissions

Reads are opt-in switches. Each write action starts **Off**. When enabling one, the customer chooses **Ask me first** (recommended) or **Allow automatically**. Store the policy per tenant, connection, action, and selected resource. When an operation requires several capabilities, the strictest setting wins.

| Service | Controls | Approval preview |
| --- | --- | --- |
| Gmail | Independently enable **Read and search mail** and **Send email** for the connected account. Send-only works without inbox access. | Sender, To/Cc/Bcc, subject, full body, and attachments. |
| Calendar | Select owned calendars. Configure **Read events**, **Create events**, and **Invite guests** separately. | Calendar, title, date, time zone, recurrence, guests, and invitation behavior. |
| GitHub | Select repositories per action. Configure **Read issues and pull requests**, **Update issue details** (title, description, labels, assignees), and **Close or reopen issues** independently. | Repository and issue number, title, and exact before-and-after changes. |

For example, a customer can allow automatic personal calendar blocks and require review for invitations. If invitations are off, explain the limit and offer a solo event for the customer to choose.

## Provider connections

1. **Start from the dashboard.** Bind each short-lived, single-use authorization attempt to the initiating session, tenant, and provider. Validate the callback, then complete linking from an authenticated same-origin request after the browser returns. Preserve the existing strict session cookie. Keep authorization codes out of logs and clean them from the landing URL.
2. **Google.** Provide separate **Connect Gmail** and **Connect Calendar** buttons using a Squire-owned web OAuth client. Request only scopes needed for the chosen features, request offline access for authorized background work, and inspect actual grants before enabling tools. Ask for added consent when needed. Use the send-only Gmail scope for a send-only customer. Enforce selected calendars and create-only behavior in Squire because Google's event-write scope is broader. Explain the impact of disabling one Squire feature versus revoking a combined Google grant. [Google OAuth](https://developers.google.com/identity/protocols/oauth2/web-server) · [Gmail scopes](https://developers.google.com/workspace/gmail/api/auth/scopes) · [Calendar scopes](https://developers.google.com/workspace/calendar/api/auth)
3. **GitHub.** Use a Squire-owned GitHub App. The customer authorizes their identity, selects an installation and repositories, and sees **Awaiting organization approval** if needed. Verify installation access and perform actions with a GitHub App user token, limited by the user's privileges, the installation grant, and Squire policy. Verify an issue-edit target is an issue because the Issues API can also address pull requests. [GitHub App user authorization](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-a-user-access-token-for-a-github-app) · [Issues API](https://docs.github.com/en/rest/issues/issues#update-an-issue)

## Advanced credentials

Under **Connected services → Advanced credentials**, provide **Add credential**. The customer chooses a supported tool or integration, gives the credential a recognizable label, enters an access token, API key, or secret in a masked field, and selects the resources and actions the agent may use. Show an example of the actions the chosen tool supports and the minimum permissions to select when issuing the credential. Keep provider sign-in as the default for Gmail, Calendar, and GitHub.

- **Entry and storage.** Submit the value over HTTPS directly to the authenticated customer's tenant credential handler using a short-lived, owner-bound setup session. Exclude the form from analytics and session replay. Encrypt the value with the tenant's existing encryption mechanism. After saving, show only the label, integration, permissions, status, and expiry if known. Offer **Replace**, **Disable**, and **Remove**.
- **Agent use.** Give the agent named tools and a credential reference. The trusted tenant executor resolves the reference and supplies the secret to the tool at call time. Bind each credential to an approved integration destination and defined operations. A model-generated URL, redirect, shell command, or group request must never redirect the credential elsewhere. Tool outputs, errors, logs, approval previews, and model memory must omit the value. Start with a bounded set of supported adapters whose destinations and operations can be enforced.
- **Permission changes.** Apply the same resource limits, approval modes, audit records, and execution checks used for OAuth. Provider-side key privileges form an additional ceiling. Validate with a documented, non-mutating provider check where available. Distinguish a saved credential from a verified one. An expired or rejected key prompts the owner to replace it.
- **Rotation and removal.** Replace the sealed value atomically, invalidate cached copies, and require fresh approval for pending actions tied to its old version. Disable or remove blocks future use immediately, including scheduled work. Removing a manually supplied secret deletes Squire's copy. Explain that the customer can revoke the original at its issuer and provide issuer-specific directions where available.

## Runtime enforcement and lifecycle

Keep customer tokens sealed within the tenant using the [existing encryption mechanism](../tenant-image/bin/squire_secrets.py). Keep shared dashboard state to necessary metadata. Before implementation, review the code exchange, refresh, and app-signing paths against the [privacy design](prd.md) and [Phase 2B plan](implementation-plan.md). Identify which process can see each credential and how Squire-owned app secrets stay isolated from customer agents.

Immediately before every external operation, the tenant executor checks ownership, authenticated private-agent context, connection identity and status, current provider grant, selected resource, and action policy. Apply the same checks to scheduled work. Only the authenticated dashboard owner can increase standing permissions. A group message or instructions inside a retrieved email cannot authorize a write.

Bind an approval to the exact action, target, connection version, and payload shown. Expire it and consume it once. A changed recipient, meeting time, or stale issue diff requires a new preview. Persist an execution identifier and outcome to prevent duplicate writes. Reconcile ambiguous provider timeouts before retrying. Show an unknown outcome if delivery cannot be established safely.

Turning an action off invalidates pending approvals and blocks queued executions for it. Disconnect disables local use immediately, invalidates cached access, and initiates credential cleanup and provider revocation as applicable. Reflect provider-side revocation, reduced repository access, or a request to reconnect in the dashboard.

## Delivery milestones and acceptance

| Milestone | Acceptance check |
| --- | --- |
| 1. Account ownership and dashboard | New and existing customers reach their own dashboard, including during provisioning and after trial expiry. Two accounts cannot view or claim each other's agents. Start Google verification preparation in parallel. |
| 2. Calendar and approvals — **Completed 2026-12-21** (PRs #13–#16) | Connect an owned calendar, read tomorrow's schedule, create a solo event automatically, and approve a guest invitation. Disable invitations while one is pending and confirm it never sends. |
| 3. GitHub — **Completed 2026-12-21** (PRs #13, #17, #18) | Select a repository, approve an issue diff, and independently control closing issues. Cover organization approval, removed repository access, a stale diff, and a pull request presented to the issue editor. |
| 4. Gmail | Verify send-only and read-only accounts, recipient previews, changed-recipient reapproval, and duplicate-send prevention. Before public inbox reading, complete applicable restricted-scope verification and security assessment, including the path from mail to model and memory. [Gmail verification requirements](https://developers.google.com/workspace/gmail/api/auth/scopes) · [Workspace user data policy](https://developers.google.com/workspace/workspace-api-user-data-developer-policy) |
| 5. Advanced credentials | With a test credential for a supported integration, run an allowed action, reject an unauthorized action or destination, rotate the secret, and remove it while work is pending. Verify isolation across tenants and absence of the value from dashboard responses, chat, logs, tool results, and traces. |
| 6. Customer pilot | Exercise all three providers with real accounts. Cover declined or partial consent, provider-side revocation, disconnect during approval, duplicate requests, uncertain timeouts, and attempted group access. Release each connection when its checks and provider requirements pass. |

**Initial scope** — One connected account per provider per customer, selected owned calendars and repositories, manually supplied credentials for supported integrations, and private-agent actions with owner-controlled automation. Additional provider accounts and shared group permissions are future decisions.
