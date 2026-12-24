'use strict';
const $ = id => document.getElementById(id);
const dashboardRoute = /^\/dashboard\/?$/.test(location.pathname);
let csrf = '', emailChallenge = '', phoneChallenge = '', account = null, refreshId = 0, renderedGroups = '';
const params = new URLSearchParams(location.hash.slice(1));
let invitation = params.get('invite') || sessionStorage.getItem('squire-invitation') || '';
let claim = dashboardRoute ? params.get('claim') || sessionStorage.getItem('squire-account-claim') || '' : '';
if (invitation) sessionStorage.setItem('squire-invitation', invitation);
if (claim) sessionStorage.setItem('squire-account-claim', claim);
if (params.has('invite') || params.has('claim')) history.replaceState(null, '', location.pathname + location.search);
// Returning from Google or GitHub: take the one-time code out of the address bar and history at once.
const returned = new URLSearchParams(location.search);
let oauthReturn = null;
if (dashboardRoute && (returned.has('code') || returned.has('error') || returned.has('setup_action'))) {
  const provider = sessionStorage.getItem('squire-oauth-provider');
  // Set only by this tab's own click on the install-screen button; see finishOAuth.
  const viaInstall = sessionStorage.getItem('squire-oauth-install') === '1';
  sessionStorage.removeItem('squire-oauth-provider'); sessionStorage.removeItem('squire-oauth-install');
  if (provider) oauthReturn = {provider, code: returned.get('code'), state: returned.get('state'), declined: returned.has('error'), setup: returned.get('setup_action'), viaInstall};
  history.replaceState(null, '', location.pathname);
}
if (dashboardRoute) {
  document.title = 'Your Squire dashboard';
  $('dashboard-intro').hidden = false;
  $('pilot-intro').hidden = $('pilot-notes').hidden = $('terms').hidden = true;
}
const zone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
const zones = typeof Intl.supportedValuesOf === 'function' ? Intl.supportedValuesOf('timeZone') : [zone, 'UTC'];
for (const item of new Set([zone, ...zones])) { const option = new Option(item.replaceAll('_', ' '), item); $('timezone').add(option); }
$('timezone').value = zone;
function notice(message, error = false) { $('notice').textContent = message; $('notice').classList.toggle('error', error); }
async function api(path, data) {
  const response = await fetch('/api/v1' + path, { method: data === undefined ? 'GET' : 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf }, ...(data === undefined ? {} : {body: JSON.stringify(data)}) });
  const value = await response.json().catch(() => ({}));
  if (!response.ok) { const error = new Error(typeof value.detail === 'string' ? value.detail : 'Please check your information and try again.'); error.status = response.status; throw error; }
  return value;
}
function action(id, handler) {
  const element = $(id); element.addEventListener(element.tagName === 'FORM' ? 'submit' : 'click', async event => {
    event.preventDefault(); const buttons = element.tagName === 'FORM' ? [...element.querySelectorAll('button')] : [element];
    buttons.forEach(button => button.disabled = true); notice('');
    try { await handler(); } catch (error) { notice(error.message, true); } finally { buttons.forEach(button => button.disabled = false); }
  });
}
function render() {
  const reserved = account?.admission_state === 'reserved';
  const needsInvitation = account?.setup_state === 'unlinked' || account?.admission_state === 'reservation_expired';
  const canReserve = !!invitation && !claim && needsInvitation && account?.pilot_admission_open;
  const showSetup = !!account && !account.trial_state && (!dashboardRoute || (reserved && account.pilot_enabled) || canReserve);
  $('login').hidden = !!account; $('setup').hidden = !showSetup;
  $('dashboard').hidden = !account?.trial_state; $('logout-button').hidden = !account;
  $('account-summary').hidden = !dashboardRoute || !account;
  if (dashboardRoute) $('terms').hidden = !showSetup;
  if (!account) return;
  csrf = account.csrf_token; $('name').value ||= account.display_name;
  if (dashboardRoute) {
    $('account-email').textContent = account.email;
    const setupMessages = {
      setup_pending: 'Setup pending. Your Squire is being prepared.',
      ready: 'Your Squire is linked to this account.',
      unavailable: 'Your linked Squire is currently unavailable.'
    };
    const canShowStatus = !showSetup && !needsInvitation && (!account.trial_state || (account.setup_state === 'setup_pending' && !['expired', 'paused', 'setup_paused'].includes(account.trial_state)));
    const setupStatus = canShowStatus ? setupMessages[account.setup_state] || '' : '';
    if ($('setup-status').textContent !== setupStatus) $('setup-status').textContent = setupStatus;
    $('setup-status').hidden = !setupStatus;
    $('invitation-help').hidden = !!claim || showSetup || !needsInvitation;
    $('claim-agent').hidden = !claim;
  }
  const pending = account.messaging?.phone_challenge;
  if (pending && !pending.verified && pending.expires_at * 1000 > Date.now()) phoneChallenge = pending.challenge_id;
  $('fallback').hidden = !pending?.fallback_nonce;
  if (pending?.fallback_nonce) { $('fallback-command').textContent = 'SQUIRE-CONNECT ' + pending.fallback_nonce; const number = (account.service_whatsapp_number || '').replace(/[^0-9]/g,''); $('fallback-link').hidden = !number; if(number) $('fallback-link').href='https://wa.me/' + number + '?text=' + encodeURIComponent($('fallback-command').textContent); }
  $('profile-form').hidden = reserved; $('phone-form').hidden = !reserved || !!phoneChallenge; $('phone-code-form').hidden = !reserved || !phoneChallenge;
  if (!account.trial_state) return;
  const state = account.trial_state;
  $('greeting').textContent = account.display_name ? `${account.display_name}’s Squire` : 'Your Squire';
  $('state').textContent = state.replaceAll('_', ' ');
  const descriptions = {setup_paused: 'Setup was paused after 24 hours without a first message. Resume within seven days of verification to keep your place.', setup_resuming: 'Your Squire is resuming setup.', extending: 'Your approved extension is being applied.', ready_unstarted: account.runtime_ready ? 'Your Squire is ready. Look for its introduction on WhatsApp, then send your first message to start your trial.' : 'Your number is verified. We’re preparing your private Squire; its introduction will arrive on WhatsApp when it’s ready.', activating: 'Your first message is safely queued while we activate your trial.', active: 'Your Squire is available on WhatsApp.', imported_active: 'Your Squire is available on WhatsApp.', paused: 'Your Squire is paused. It will not process new conversations.', expired: 'Your trial has ended. Request more time if you’d like to keep exploring.', deleted: 'Your account is disabled. Removal of its agent storage is queued.'};
  const pilotActions = !dashboardRoute || account.pilot_enabled;
  $('status-text').textContent = state === 'expired' && !pilotActions ? 'Your trial has ended.' : descriptions[state] || 'Checking your Squire’s status.';
  $('trial-details').textContent = state === 'expired' ? '' : state === 'imported_active' ? 'Your existing Squire continues without a trial expiry. Approved groups use their own capped model allowance.' : account.expires_at ? `${account.turns_used} of ${account.daily_turn_limit} turns used in the current trial day. Trial ends ${new Date(account.expires_at).toLocaleString()}.` : 'Your 72-hour trial has not started yet.';
  $('group-management').hidden = $('trial-actions').hidden = !pilotActions;
  $('group-button').disabled = !['active', 'ready_unstarted', 'imported_active'].includes(state);
  $('resume-button').hidden = state !== 'setup_paused';
  $('pause-button').hidden = ['paused', 'expired', 'deleted', 'setup_paused', 'setup_resuming', 'extending'].includes(state);
  renderGroups();
}
function renderGroups() {
  const list = $('groups');
  const groups = account.messaging?.groups || [];
  const rendered = JSON.stringify(groups);
  if (renderedGroups === rendered) return;
  renderedGroups = rendered;
  list.replaceChildren();
  for (const group of groups) { const li = document.createElement('li'); li.textContent = `Approved group · ${group.active ? (group.ready ? 'ready' : 'preparing') : 'paused'} · ${group.mode || 'addressed'}`; if (group.active) { const remove = document.createElement('button'); remove.className = 'quiet'; remove.textContent = 'Remove approval'; remove.addEventListener('click', async () => { try { await api('/groups/' + encodeURIComponent(group.conversation_id), {active:false}); await refresh(); } catch(error) { notice(error.message, true); } }); li.append(' ', remove); } list.append(li); }
}
async function loadApprovals() {
  if (!account?.tenant_id || document.activeElement?.tagName === 'TEXTAREA') return;
  const id = refreshId;
  const response = await api('/approvals');
  if (id !== refreshId || document.activeElement?.tagName === 'TEXTAREA') return;
  $('approvals').replaceChildren();
  $('approval-panel').hidden = !response.approvals?.length;
  for (const approval of response.approvals || []) {
    const card = document.createElement('div'), summary = document.createElement('p');
    summary.textContent = approval.summary; card.append(summary);
    const owner = account.account_id;
    const send = async (decision, result) => { try { await api('/approvals/' + encodeURIComponent(approval.approval_id), {decision, ...(result === undefined ? {} : {result})}); if (owner === account?.account_id) await loadApprovals(); } catch(error) { if (owner === account?.account_id) notice(error.message, true); } };
    if (['pending', 'requested'].includes(approval.state)) {
      for (const decision of ['approve', 'deny']) { const button = document.createElement('button'); button.className = 'secondary'; button.textContent = decision === 'approve' ? 'Approve private action' : 'Deny'; button.onclick = () => send(decision); card.append(button); }
    } else if (approval.result != null && !['released', 'denied'].includes(approval.state)) {
      const selection = document.createElement('textarea'); selection.value = approval.result; selection.maxLength = 10000; selection.setAttribute('aria-label', 'Selected result to share with the group'); card.append(selection);
      const button = document.createElement('button'); button.textContent = 'Share selected result with group'; button.onclick = () => send('release', selection.value); card.append(button);
    } else { const state = document.createElement('p'); state.textContent = approval.state; card.append(state); }
    $('approvals').append(card);
  }
}
// ---- Connected services (Calendar, Gmail, GitHub). Server data is only ever placed with textContent. ----
// actions: [id, label, write]. A write action can be held for approval ("Ask me first"); the rest are only Off or On.
// github.code is deliberately not a write action: the agent pushes with git directly, so no single change can be paused.
const SERVICES = {
  google_calendar: {name: 'Google Calendar', resources: 'calendars', actions: [['calendar.read_events', 'Read events'], ['calendar.create_event', 'Create events', true], ['calendar.invite_guests', 'Invite guests', true]]},
  gmail: {name: 'Gmail', resources: 'mailboxes', actions: [['gmail.read', 'Read and search email'], ['gmail.send', 'Send email', true]],
    note: 'Even with “Allow automatically”, Google sometimes wants your own yes before an email goes out. It then waits for you on this page.'},
  github: {name: 'GitHub', resources: 'repositories', actions: [['github.read', 'Read issues and pull requests'], ['github.update_issue', 'Update issue details', true], ['github.close_issue', 'Close or reopen issues', true], ['github.code', 'Edit and merge code']],
    note: 'Edit and merge code lets Squire push commits and open and merge pull requests in that repository without asking first. Protect important branches with GitHub’s branch protection rules.'}
};
const ACTION_LABELS = Object.fromEntries(Object.values(SERVICES).flatMap(service => service.actions.map(([id, label]) => [id, label])));
// What Google itself was asked to allow. A Gmail action without its scope cannot be switched on here.
const GMAIL_SCOPES = {'gmail.read': 'https://www.googleapis.com/auth/gmail.readonly', 'gmail.send': 'https://www.googleapis.com/auth/gmail.send'};
const granted = (connection, action) => !GMAIL_SCOPES[action] || (connection.scopes || []).includes(GMAIL_SCOPES[action]);
// Google's one-page "Personal mode" setup. isAgent must stay: without it Google refuses the app's requests.
const GOOGLE_SETUP = 'https://console.cloud.google.com/auth/overview/personal?apis=ws,wsmcp,tasksmcp&clientType=web&isAgent=true';
// The only places a Connect button may send the browser, whatever the API answers.
const AUTHORIZE_ORIGINS = ['https://accounts.google.com', 'https://github.com'];
let connectionsDirty = false, renderedCards = '', renderedActionApprovals = '', renderedActivity = '';
function el(tag, text, className) { const node = document.createElement(tag); if (text != null) node.textContent = text; if (className) node.className = className; return node; }
const when = seconds => new Date(seconds * 1000).toLocaleString();
const show = value => value == null || value === '' ? '(empty)' : Array.isArray(value) ? (value.length ? value.map(String).join(', ') : '(none)') : typeof value === 'object' ? JSON.stringify(value) : String(value);
// Link https: only, so a javascript: or data: address coming from an agent stays inert.
function safeLink(url, text) {
  try { if (new URL(url).protocol !== 'https:') return null; } catch { return null; }
  const link = el('a', text); link.href = url; link.target = '_blank'; link.rel = 'noopener noreferrer'; return link;
}
function liveButton(label, className, handler) {
  const button = el('button', label, className); button.type = 'button';
  button.addEventListener('click', async () => {
    const owner = account?.account_id; button.disabled = true; notice('');
    try { await handler(); } catch (error) { if (owner === account?.account_id) notice(error.message, true); } finally { button.disabled = false; }
  });
  return button;
}
// install: begin at GitHub's install screen (pick the account and repositories, then sign in) rather than a bare sign-in.
async function startConnection(provider, install = false, access) {
  const { authorize_url } = await api(`/connections/${provider}/start`, {install, ...(access && {access})});
  if (!AUTHORIZE_ORIGINS.includes(new URL(authorize_url).origin)) throw new Error('Unexpected sign-in address. Nothing was connected.');
  // The provider's redirect does not say which service it was for.
  sessionStorage.setItem('squire-oauth-provider', provider);
  if (install) sessionStorage.setItem('squire-oauth-install', '1'); else sessionStorage.removeItem('squire-oauth-install');
  location.assign(authorize_url);
}
async function endConnection(provider) {
  const name = SERVICES[provider].name;
  if (!confirm(`Disconnect ${name}? Your Squire loses access and your choices for it are cleared.`)) return;
  const result = await api(`/connections/${provider}/disconnect`, {});
  await loadConnections(provider);
  notice(result.provider_revoked ? `${name} is disconnected.` : `${name} is disconnected from your Squire. To finish, also remove Squire in your ${name} account’s connected apps.`);
}
// One full replacement of a service's choices; the vault rejects anything partial.
function saveChoices(provider, choices) {
  const policies = {};
  for (const [resource, modes] of choices) for (const [action, mode] of Object.entries(modes)) (policies[action] ||= {})[resource] = mode;
  return api(`/connections/${provider}/settings`, {resources: choices.map(([resource]) => resource), policies});
}
// A first connection, and anything newly ticked, starts with everything allowed, except sending email:
// an inbox holds text from strangers, so the owner sees each email first unless they choose otherwise.
const startMode = action => action === 'gmail.send' ? 'ask' : 'auto';
const allowAll = (provider, connection) => Object.fromEntries(SERVICES[provider].actions.map(([action]) => [action, granted(connection, action) ? startMode(action) : 'off']));
const awaitingDefaults = new Set();
// Switch on everything for a first connection, once it has something to switch on. True when it did.
async function applyDefaults(data) {
  let applied = false;
  for (const provider of [...awaitingDefaults]) {
    const connection = (data.connections || []).find(item => item.provider === provider);
    if (!data.available) continue;
    // Gone, or the owner already chose something: the defaults no longer apply.
    if (!connection || connection.resources?.some(resource => resource.selected)) { awaitingDefaults.delete(provider); continue; }
    const usable = (connection.resources || []).filter(resource => resource.status !== 'access_removed');
    if (!usable.length) continue;
    awaitingDefaults.delete(provider);
    await saveChoices(provider, usable.map(resource => [resource.id, allowAll(provider, connection)]));
    applied = true;
  }
  return applied;
}
async function finishOAuth() {
  const back = oauthReturn; oauthReturn = null;
  if (!back || !Object.hasOwn(SERVICES, back.provider) || !account?.tenant_id) return;
  const name = SERVICES[back.provider].name, find = data => (data.connections || []).find(item => item.provider === back.provider);
  if (back.viaInstall && !back.declined && !(back.code && back.state) && (back.code || back.setup)) {
    // Back from GitHub's install screen without a code we can tie to this session (GitHub may not
    // return our state, or may skip its sign-in). Such a code is never used: sign in normally instead.
    // Only after this tab's own click on the install button, so a crafted link cannot start a sign-in.
    await startConnection('github');
    return;
  }
  if (back.declined || !back.code || !back.state) { notice(`${name} was not connected because the request was not approved.`); return; }
  // Reconnecting keeps the owner's existing choices; only a first connection gets the defaults.
  // An unreachable vault says nothing either way, so it must not be taken for "never connected".
  const before = await api('/connections').catch(() => ({})), had = !before.available || find(before);
  await api(`/connections/${back.provider}/complete`, {code: back.code, state: back.state});
  let opened = false;
  if (!had) {
    // Nothing to switch on yet (GitHub app not installed, or the agent did not answer): do it when they appear.
    awaitingDefaults.add(back.provider);
    try { opened = await applyDefaults(await api('/connections')); } catch { /* the connection itself succeeded */ }
  }
  if (opened && back.provider === 'gmail') notice('Gmail is connected. Your Squire asks you before it sends any email. Open Permissions below to change that.');
  else notice(opened ? `${name} is connected and your Squire may use all of it. Open Permissions below to limit what it may do.` : `${name} is connected. Open Permissions below to choose what your Squire may use.`);
}
// Which permission panels are open, so the 10-second refresh does not snap them shut.
const openPanels = new Set();
function panel(key, summary, className) {
  const node = el('details', null, className); node.open = openPanels.has(key); node.append(el('summary', summary));
  node.addEventListener('toggle', () => { node.open ? openPanels.add(key) : openPanels.delete(key); });
  return node;
}
function settingsForm(provider, connection, installUrl) {
  const service = SERVICES[provider], resources = connection.resources || [], owner = account?.account_id;
  const used = resources.filter(resource => resource.selected).length;
  const form = panel(provider, `Permissions · ${used} of ${resources.length} ${service.resources} in use`, 'permissions');
  if (provider === 'github') {
    const more = safeLink(installUrl, 'Add repositories or another GitHub account');
    if (more) { const hint = el('p', 'Your Squire can only see repositories where the Squire app is installed. ', 'hint'); hint.append(more, '. New ones appear here within a minute.'); form.append(hint); }
  }
  if (!resources.length) { form.append(el('p', `No ${service.resources} are available yet.`, 'hint')); return form; }
  form.append(el('p', `Tick the ${service.resources} your Squire may use. Changes are saved as you make them.`, 'hint'));
  if (service.note) form.append(el('p', service.note, 'hint'));
  let timer, queue = Promise.resolve();
  const collect = () => [...form.querySelectorAll('fieldset')].filter(set => set.querySelector('input').checked)
    .map(set => [set.querySelector('input').value, Object.fromEntries([...set.querySelectorAll('select')].map(select => [select.dataset.action, select.value]))]);
  const save = () => {
    // Saves run one after another so an older choice can never land after a newer one.
    queue = queue.then(async () => {
      if (owner !== account?.account_id) return;
      const sent = collect();
      try {
        const saved = await saveChoices(provider, sent);
        if (owner !== account?.account_id) return;
        // Only when nothing changed meanwhile is the page level with the vault again.
        if (JSON.stringify(sent) === JSON.stringify(collect())) connectionsDirty = false;
        notice(saved.revoke_failed ? 'Saved, but GitHub did not confirm that code access was switched off. Change any setting again in a minute to retry.' : 'Saved.', !!saved.revoke_failed);
      } catch (error) {
        if (owner !== account?.account_id) return;
        // Show what is really in force rather than choices that did not save.
        await loadConnections(provider).catch(() => { connectionsDirty = false; renderedCards = ''; });
        notice(`Your ${service.name} choices could not be saved: ${error.message}`, true);
      }
    });
  };
  // Unsaved choices must survive the 10-second refresh; the short wait folds a burst of clicks into one save.
  form.addEventListener('change', () => { connectionsDirty = true; clearTimeout(timer); timer = setTimeout(save, 400); });
  const boxes = [];
  for (const resource of resources) {
    const set = el('fieldset'), legend = el('legend'), tick = el('label', null, 'check'), box = el('input');
    const options = panel(provider + '/' + resource.id, 'What your Squire may do');
    box.type = 'checkbox'; box.value = resource.id; box.checked = !!resource.selected;
    tick.append(box, el('span', resource.status === 'access_removed' ? `${resource.name} (access removed)` : resource.name));
    legend.append(tick); options.hidden = !box.checked;
    box.addEventListener('change', () => { options.hidden = !box.checked; });
    if (resource.status !== 'access_removed') boxes.push(box);
    for (const [action, label, write] of service.actions) {
      const field = el('label', label), select = el('select'); select.dataset.action = action;
      const allowed = granted(connection, action);
      if (!allowed) field.append(el('span', ' (not allowed at Google; use “Change Google permissions” below)', 'hint'));
      for (const [value, text] of !allowed ? [['off', 'Off']] : write ? [['off', 'Off'], ['ask', 'Ask me first'], ['auto', 'Allow automatically']] : [['off', 'Off'], ['auto', 'On']]) select.add(new Option(text, value));
      // Something not yet ticked starts fully allowed when it is ticked; a ticked one shows what is in force.
      select.value = connection.policies?.[action]?.[resource.id] || (resource.selected ? 'off' : startMode(action));
      if (select.selectedIndex < 0) select.value = 'off';
      field.append(select); options.append(field);
    }
    set.append(legend, options); form.append(set);
  }
  if (boxes.some(box => !box.checked)) {
    const all = el('button', `Use all ${service.resources}`, 'secondary'); all.type = 'button';
    all.addEventListener('click', () => { for (const box of boxes) if (!box.checked) { box.checked = true; box.dispatchEvent(new Event('change', {bubbles: true})); } });
    form.querySelector('fieldset').before(all);
  }
  return form;
}
// Gmail sign-in. Google has each person make their own private app; its two codes go to their Squire's vault.
function gmailForm(data, saved) {
  const connection = (data.connections || []).find(item => item.provider === 'gmail');
  const form = el('form'), fields = [];
  const input = (label, type) => {
    const field = el('label', label), box = el('input');
    box.type = type; box.required = true; box.autocomplete = 'off'; box.spellcheck = false; box.dataset.googleCode = '';
    field.append(box); fields.push(box); return field;
  };
  if (!saved) {
    const steps = el('ol'), address = data.providers?.gmail?.redirect_uri || '';
    const open = el('li', 'In your own browser, signed in to the Google account you want to connect, '); open.append(safeLink(GOOGLE_SETUP, 'open Google’s setup page'), '. Any project and app name will do.');
    const paste = el('li', 'Where Google asks for an “Authorized redirect URI”, paste this address:'); paste.append(el('code', address), liveButton('Copy address', 'quiet', async () => { await navigator.clipboard.writeText(address); notice('Copied.'); }));
    steps.append(open, paste, el('li', 'Leave the type as “Web application” and leave “Use this client for an AI-powered agent” ticked. Accept Google’s terms and continue.'),
      el('li', 'Google now shows a Client ID and a Client secret. It shows the secret only once, so copy both here before closing that page.'));
    form.append(el('p', 'Google asks each person to create their own private app for this, once. It takes a few minutes. A work or school account may need its administrator’s permission.', 'hint'), steps, input('Client ID', 'text'), input('Client secret', 'password'));
  }
  const choices = [['read', 'Read and search my email'], ['send', 'Send email as me']].map(([value, label]) => {
    const tick = el('label', null, 'check'), box = el('input'); box.type = 'checkbox'; box.value = value; box.checked = !connection || granted(connection, 'gmail.' + value);
    tick.append(box, el('span', label)); form.append(tick); return box;
  });
  if (!saved && connection?.status === 'connected') form.append(el('p', 'A different Google app disconnects Gmail until you finish signing in again.', 'hint'));
  form.append(el('p', 'Email your Squire reads is sent to the AI model it runs on, and your Squire may remember parts of it. You can disconnect at any time.', 'hint'));
  const submit = el('button', 'Continue to Google', 'secondary'); form.append(submit);
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const owner = account?.account_id, access = choices.filter(box => box.checked).map(box => box.value);
    if (!access.length) return notice('Tick at least one thing your Squire may do with your email.', true);
    submit.disabled = true; notice('');
    let stored = false;
    try {
      if (!saved) {
        await api('/connections/gmail/client', {client_id: fields[0].value, client_secret: fields[1].value});
        stored = true; for (const box of fields) box.value = ''; // the vault has them now; do not keep the secret in the page
      }
      await startConnection('gmail', false, access);
    } catch (error) {
      if (stored) {
        await loadConnections('gmail').catch(() => {});
        // The form was redrawn without the code fields; what the owner ticked still stands.
        for (const box of document.querySelectorAll('[data-provider="gmail"] form input[type="checkbox"]')) box.checked = access.includes(box.value);
      }
      if (owner === account?.account_id) notice(error.message, true);
    } finally { submit.disabled = false; }
  });
  return form;
}
// The sign-in form, folded away behind `label`, with a way back to the setup steps once the codes are saved.
function gmailSetup(data, label) {
  const box = panel('gmail/setup', label), saved = !!data.google_client;
  box.append(gmailForm(data, saved));
  if (saved) {
    const other = el('button', 'Enter the codes again or use a different Google app', 'quiet'); other.type = 'button';
    other.addEventListener('click', () => { box.querySelector('form').replaceWith(gmailForm(data, false)); other.remove(); box.querySelector('input').focus(); });
    box.append(other);
  }
  return box;
}
function serviceCard(provider, data) {
  const service = SERVICES[provider], info = data.providers?.[provider] || {};
  const connection = (data.connections || []).find(item => item.provider === provider);
  const card = el('section', null, 'service'), heading = el('h3', service.name), status = el('p');
  card.dataset.provider = provider; heading.tabIndex = -1; card.append(heading, status);
  const connect = label => liveButton(label, 'secondary', () => startConnection(provider));
  const disconnect = () => liveButton('Disconnect', 'quiet', () => endConnection(provider));
  if (!data.available) status.textContent = 'Unavailable right now.';
  // An agent that has not been updated yet does not mention google_client at all.
  else if (!connection && (!info.configured || (provider === 'gmail' && data.google_client == null))) status.textContent = 'Not available yet.';
  else if (!connection && provider === 'github') {
    status.textContent = 'Not connected. On GitHub you choose the account and the repositories your Squire may see. If GitHub shows Squire’s settings instead of bringing you back here, return to this page and use the second button.';
    card.append(liveButton('Connect GitHub', 'secondary', () => startConnection(provider, true)), liveButton('Squire is already installed on my GitHub', 'quiet', () => startConnection(provider)));
  }
  else if (!connection && provider === 'gmail') { status.textContent = 'Not connected.'; card.append(gmailSetup(data, 'Connect Gmail')); }
  else if (!connection) { status.textContent = 'Not connected.'; card.append(connect('Connect ' + service.name)); }
  else if (connection.status === 'reconnect_required') { status.textContent = `Reconnect required. ${service.name} no longer accepts your Squire’s access for ${connection.identity}.`; card.append(provider === 'gmail' ? gmailSetup(data, 'Reconnect Gmail') : connect('Reconnect ' + service.name), disconnect()); }
  else if (connection.status === 'awaiting_installation') {
    status.textContent = `Connected as ${connection.identity}. Awaiting organization approval: the Squire app is not yet installed on an account or organization you can use. `;
    const link = safeLink(info.install_url, 'Install or request the Squire app on GitHub'); if (link) status.append(link);
    card.append(disconnect());
  } else {
    status.textContent = `Connected as ${connection.identity}.`;
    // Accounts where the Squire app's code permissions still await the customer's acceptance on GitHub.
    for (const pending of connection.code_pending || []) {
      const waiting = el('p', `GitHub is waiting for you to accept Squire’s code permissions for ${pending.account}. Until you accept, your Squire cannot edit or merge code in that account’s repositories. `);
      // safeLink admits any https address; this one must lead to GitHub and nowhere else.
      const link = pending.url && safeLink(pending.url, 'Review on GitHub'); if (link?.origin === 'https://github.com') waiting.append(link);
      card.append(waiting);
    }
    card.append(settingsForm(provider, connection, info.install_url));
    if (provider === 'gmail') card.append(gmailSetup(data, 'Change Google permissions'));
    card.append(disconnect()); }
  return card;
}
function previewRows(approval) {
  const preview = approval.preview && typeof approval.preview === 'object' ? {...approval.preview} : {}, rows = [];
  const take = (key, label, format = show) => { if (preview[key] != null) rows.push([label, format(preview[key])]); delete preview[key]; };
  delete preview.google; // shown by approvalCard
  if (approval.provider === 'gmail') {
    take('from', 'From'); take('to', 'To'); take('cc', 'Cc'); take('bcc', 'Bcc'); take('subject', 'Subject'); take('body', 'Message');
    take('already_sent', 'Careful', () => 'This exact email was already sent, or may have been, in the last hour. Approving sends it again.');
    take('is_reply', 'Conversation', reply => reply ? 'Added to an existing conversation' : 'Starts a new conversation');
  } else if (approval.provider === 'google_calendar') {
    take('calendar', 'Calendar'); take('title', 'Title'); take('start', 'Starts'); take('end', 'Ends'); take('time_zone', 'Time zone'); take('recurrence', 'Repeats'); take('location', 'Location'); take('description', 'Description'); take('guests', 'Guests');
    take('sends_invitations', 'Invitations', sent => sent ? 'Invitations will be sent to every guest' : 'No invitations will be sent');
  } else {
    take('repository', 'Repository'); take('number', 'Issue', number => '#' + number); take('title', 'Current title');
    const changes = preview.changes && typeof preview.changes === 'object' ? preview.changes : {}; delete preview.changes;
    for (const [field, change] of Object.entries(changes)) rows.push([`${field}: before`, show(change?.before)], [`${field}: after`, show(change?.after)]);
  }
  // Never hide part of what is being approved: fields this page does not know are shown as they are.
  for (const [key, value] of Object.entries(preview)) if (value != null) rows.push([key, show(value)]);
  if (!rows.length) rows.push(['Where', show(approval.resource)]);
  return rows;
}
function approvalCard(approval) {
  const card = el('div', null, 'approval'), details = el('dl');
  card.append(el('h4', `${SERVICES[approval.provider]?.name || approval.provider}: ${ACTION_LABELS[approval.action] || approval.action}`));
  for (const [term, value] of previewRows(approval)) details.append(el('dt', term), el('dd', value));
  // Google can ask a question of its own. Its answers, including "always" ones, are the owner's to pick.
  const heading = card.querySelector('h4'); heading.tabIndex = -1; heading.id = 'approval-' + approval.id;
  const google = approval.preview?.google, choices = (google?.choices || []).filter(choice => String(choice.id).startsWith('ALLOW_'));
  if (google) {
    const asks = el('dd');
    // Google writes **bold** in its message; everything else is shown as it is.
    String(google.message || '').split(/\*\*(.+?)\*\*/).forEach((part, index) => asks.append(index % 2 ? el('strong', part) : part));
    if (google.title) asks.append('\n\n' + google.title);
    details.append(el('dt', 'Google asks'), asks);
  }
  card.append(details, el('p', `Expires ${when(approval.expires_at)}.`, 'hint'));
  if (choices.length > 1) card.append(el('p', 'Google remembers an “always” answer for up to 90 days, and it covers more than this one request.', 'hint'));
  const outcomes = {done: 'Done.', pending: 'Nothing has been done yet. Google also wants your answer: see “Google asks” below.', denied: 'Declined. Nothing was changed.', failed: 'Approved, but the action failed.', stale: 'Not done: it changed after this preview was made. Ask your Squire to try again.', unknown: 'Approved, but the outcome could not be confirmed. Check before asking again.'};
  const answers = google ? choices.map(({id, label}, index) => ['approve', label, index ? 'secondary' : '', id]) : [['approve', 'Approve', '']];
  for (const [decision, label, className, choice] of [...answers, ['deny', 'Decline', 'secondary']]) card.append(liveButton(label, className, async () => {
    let result;
    try {
      result = await api('/connections/approvals/' + encodeURIComponent(approval.id), {decision, ...(choice && {choice, question: google.id})});
      notice(outcomes[result.state] || 'Recorded.', ['pending', 'failed', 'stale', 'unknown'].includes(result.state));
    } finally {
      await loadConnections('approvals').catch(() => {});
      if (result?.state === 'pending') $('approval-' + approval.id)?.focus(); // the same card, now with Google's question
    }
  }));
  return card;
}
function activityItem(entry) {
  const allowed = {auto: 'allowed automatically', ask: 'approved by you'}, outcomes = {done: 'done', failed: 'failed', stale: 'not done (it had changed)', unknown: 'outcome unknown'};
  const item = el('li', [when(entry.at), SERVICES[entry.provider]?.name || entry.provider, ACTION_LABELS[entry.action] || entry.action, entry.resource, allowed[entry.mode] || entry.mode, outcomes[entry.outcome] || entry.outcome].join(' · '));
  const link = entry.url && safeLink(entry.url, 'Open'); if (link) item.append(' · ', link);
  return item;
}
function renderConnections(data, focus) {
  $('connections').hidden = false;
  const status = data.available ? '' : 'Connected services are unavailable right now. This page keeps trying.';
  if ($('connections-status').textContent !== status) $('connections-status').textContent = status;
  const cards = JSON.stringify([data.available, data.providers, data.connections, data.google_client]);
  // Leave the form alone while it has unsaved choices or the keyboard focus, unless the customer just acted on it.
  const force = focus && focus !== 'approvals';
  if (force || (cards !== renderedCards && !connectionsDirty && !$('connection-cards').contains(document.activeElement))) {
    connectionsDirty = false;
    // Google shows the secret only once, so a redraw keeps the Gmail card while its codes are being typed.
    const gmail = document.querySelector('#connection-cards [data-provider="gmail"]');
    const typing = focus !== 'gmail' && [...(gmail?.querySelectorAll('[data-google-code]') || [])].some(box => box.value);
    renderedCards = typing ? '' : cards; // a kept card still has to catch up later
    $('connection-cards').replaceChildren(...Object.keys(SERVICES).map(provider => provider === 'gmail' && typing ? gmail : serviceCard(provider, data)));
  }
  const approvals = JSON.stringify(data.approvals || []);
  if (approvals !== renderedActionApprovals) { renderedActionApprovals = approvals; $('action-approval-list').replaceChildren(...(data.approvals || []).map(approvalCard)); }
  $('action-approvals').hidden = !data.approvals?.length;
  const activity = JSON.stringify(data.activity || []);
  if (activity !== renderedActivity) { renderedActivity = activity; $('activity-list').replaceChildren(...(data.activity || []).map(activityItem)); }
  $('activity').hidden = !data.activity?.length;
  // The control the customer just used was replaced; put focus somewhere meaningful.
  if (focus) (document.querySelector(`#connection-cards [data-provider="${focus}"] h3`) || $('connections-heading')).focus();
}
async function loadConnections(focus) {
  if (!dashboardRoute || !account?.tenant_id || !account.pilot_enabled || account.setup_state !== 'ready') { $('connections').hidden = true; return; }
  const id = refreshId, owner = account.account_id;
  let data;
  try { data = await api('/connections'); if (awaitingDefaults.size && await applyDefaults(data)) data = await api('/connections'); }
  catch (error) { if (error.status === 409 && owner === account?.account_id) { $('connections').hidden = true; return; } throw error; }
  // A reload the customer asked for must land even if the timer refresh started meanwhile.
  if (focus ? owner !== account?.account_id : id !== refreshId) return;
  renderConnections(data, focus);
}
function clearAccountFields() {
  csrf = emailChallenge = phoneChallenge = '';
  for (const id of ['login-form', 'code-form', 'profile-form', 'phone-form', 'phone-code-form']) $(id).reset();
  $('timezone').value = zone;
  for (const id of ['code-form', 'group-instructions', 'approval-panel', 'fallback', 'fallback-link']) $(id).hidden = true;
  for (const id of ['account-email', 'greeting', 'setup-status', 'state', 'status-text', 'trial-details', 'fallback-command', 'group-command', 'approvals', 'groups']) $(id).replaceChildren();
  $('fallback-link').removeAttribute('href');
  renderedGroups = renderedCards = renderedActionApprovals = renderedActivity = '';
  // A pending provider return belongs to the session that started it.
  oauthReturn = null; connectionsDirty = false; awaitingDefaults.clear();
  for (const id of ['connections', 'action-approvals', 'activity']) $(id).hidden = true;
  for (const id of ['connection-cards', 'action-approval-list', 'activity-list', 'connections-status']) $(id).replaceChildren();
}
function signedOut() {
  refreshId++;
  account = null;
  clearAccountFields();
  render();
}
async function refresh() {
  const id = ++refreshId;
  let next;
  try { next = await api(dashboardRoute ? '/account' : '/me'); }
  catch (error) {
    if (id !== refreshId) return;
    if (error.status === 401) { signedOut(); notice(''); }
    else { if (!account) render(); notice(error.message, true); }
    return;
  }
  if (id !== refreshId) return;
  const signingIn = !account && emailChallenge;
  if (!account) notice('');
  else if (account.account_id !== next.account_id) { clearAccountFields(); notice(''); }
  else if (dashboardRoute) next.messaging = account.messaging;
  account = next;
  render();
  if (dashboardRoute && signingIn) $('account-heading').focus();
  if (dashboardRoute && account.pilot_enabled && (account.admission_state === 'reserved' || account.trial_state)) {
    try {
      const {account_id, messaging} = await api('/me');
      if (id !== refreshId || account_id !== account.account_id) return;
      account.messaging = messaging;
      render();
    } catch (error) { if (id === refreshId) notice(error.message, true); }
  }
  if (id === refreshId && account.trial_state && (!dashboardRoute || account.pilot_enabled)) {
    try { await loadApprovals(); } catch (error) { if (id === refreshId) notice(error.message, true); }
  }
  if (id === refreshId && dashboardRoute) {
    let failure;
    try { await finishOAuth(); } catch (error) { failure = error; }
    try { await loadConnections(); } catch (error) { failure ||= error; }
    if (failure && id === refreshId) notice(failure.message, true);
  }
}
action('login-form', async () => { const result = await api('/auth/start', {email: $('email').value, invitation, ...(claim ? {claim} : {})}); emailChallenge = result.challenge_id; $('email-code').value = ''; $('code-form').hidden = false; notice(result.status); $('email-code').focus(); });
action('code-form', async () => { const result = await api('/auth/verify', {challenge_id: emailChallenge, code: $('email-code').value, ...(claim ? {claim} : {})}); csrf = result.csrf_token; await refresh(); });
action('google-button', async () => {
  const { authorize_url } = await api('/auth/google/start', {});
  if (!AUTHORIZE_ORIGINS.includes(new URL(authorize_url).origin)) throw new Error('Unexpected sign-in address. You were not signed in.');
  sessionStorage.setItem('squire-oauth-provider', 'signin');
  location.assign(authorize_url);
});
// Back from Google after "Continue with Google". Runs before the first refresh, which then finds the new session.
async function finishGoogleSignIn() {
  const back = oauthReturn; oauthReturn = null;
  if (back.declined || !back.code || !back.state) throw new Error('You were not signed in because Google did not confirm it.');
  await api('/auth/google/complete', {code: back.code, state: back.state, invitation, claim});
}
action('claim-button', async () => {
  await api('/account/claim', {invitation: claim});
  claim = '';
  sessionStorage.removeItem('squire-account-claim');
  await refresh();
  $('account-heading').focus();
  notice('Your Squire is now linked to this account.');
});
action('profile-form', async () => { await api('/trial', {invitation, display_name: $('name').value, timezone: $('timezone').value, consent_version: account.consent_version}); await refresh(); });
action('phone-form', async () => { const owner = account.account_id; const result = await api('/phone/challenge', {operation_id: crypto.randomUUID(), phone: $('phone').value}); if (owner !== account?.account_id) return; phoneChallenge = result.challenge_id; $('phone-code-form').hidden = false; notice(`A verification code is being sent to ${result.masked_phone || 'your WhatsApp number'}.`); $('phone-code').focus(); });
function finishSetup() { invitation = phoneChallenge = ''; sessionStorage.removeItem('squire-invitation'); }
action('fallback-check', async () => { const result=await api('/phone/status',{}); if(result.verified) { finishSetup(); await refresh(); } else notice('Verification has not arrived yet. Send the command from the WhatsApp number you registered, then check again.'); });
action('phone-code-form', async () => { await api('/phone/verify', {challenge_id: phoneChallenge, code: $('phone-code').value}); finishSetup(); await refresh(); });
action('group-button', async () => { const owner = account.account_id; const result = await api('/groups/claims', {}); if (owner !== account?.account_id) return; $('group-command').textContent = result.command || `!squire claim ${result.nonce}`; $('group-instructions').hidden = false; });
action('resume-button', async () => { await api('/trial/resume', {}); await refresh(); });
action('extension-button', async () => { await api('/trial/extension', {}); notice('Your extension request has been recorded.'); });
action('pause-button', async () => { await api('/account/state', {state: 'paused'}); await refresh(); });
action('delete-button', async () => { if (!confirm('Delete your Squire account and its agent storage? This cannot be undone.')) return; await api('/account/state', {state: 'deleted'}); signedOut(); notice('Your account is disabled and deletion is queued.'); });
action('logout-button', async () => { await api('/auth/logout', {}); signedOut(); $('email').focus(); });
(async () => {
  let failure;
  if (oauthReturn?.provider === 'signin') try { await finishGoogleSignIn(); } catch (error) { failure = error; }
  await refresh();
  if (failure && !account) notice(failure.message, true);
})();
setInterval(() => { if (account && !document.hidden) refresh(); }, 10000);
