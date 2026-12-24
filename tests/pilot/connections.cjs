// Connected-services dashboard steps. The vault and the provider consent page are
// stood in for by browser routes, so this checks the page's own behaviour: the
// control-api side is covered by apps/control-api/tests/test_connections.py.
const assert = require('node:assert/strict');

module.exports = async function connectionsChecks(page, web, note) {
  const calls = [];
  const vault = {available: true, connections: [], approvals: [], activity: [],
    providers: {google_calendar: {configured: true}, gmail: {configured: true, redirect_uri: web + '/dashboard'}, github: {configured: true, install_url: 'https://github.com/apps/squire-fixture/installations/new'}}};
  const calendar = () => ({provider: 'google_calendar', identity: 'owner@fixture.invalid', status: 'connected', scopes: [], version: 1, policies: {},
    resources: [{id: 'primary', name: 'Personal', selected: false, status: 'ok'}, {id: 'old', name: 'Old team', selected: false, status: 'access_removed'}]});
  const github = () => ({provider: 'github', identity: 'octo-owner', status: 'connected', scopes: [], version: 1, policies: {},
    resources: [{id: 'octo-owner/site', name: 'octo-owner/site', selected: false, status: 'ok'}, {id: 'octo-org/api', name: 'octo-org/api', selected: false, status: 'ok'}]});
  await page.route('**/api/v1/connections**', async route => {
    const request = route.request(), path = new URL(request.url()).pathname.split('/api/v1/connections')[1];
    const body = request.method() === 'POST' ? request.postDataJSON() : undefined;
    calls.push({path, body, csrf: request.headers()['x-csrf-token']});
    if (path === '') return route.fulfill({json: vault});
    if (path === '/google_calendar/start') return route.fulfill({json: {authorize_url: 'https://accounts.google.com/o/oauth2/v2/auth?state=fixture-state'}});
    if (path === '/github/start') return route.fulfill({json: {authorize_url: 'https://github.com.attacker.invalid/login/oauth/authorize'}});
    if (path === '/google_calendar/complete') { if (vault.connections.length) vault.connections[0].status = 'connected'; else vault.connections = [calendar()]; return route.fulfill({json: {connected: true}}); }
    if (path === '/google_calendar/settings') {
      const connection = vault.connections[0];
      connection.policies = body.policies;
      for (const resource of connection.resources) resource.selected = body.resources.includes(resource.id);
      // Hostile text in a preview must stay text.
      vault.approvals = [{id: 'approval-1', provider: 'google_calendar', action: 'calendar.create_event', resource: 'primary', state: 'pending',
        created_at: Date.now() / 1000, expires_at: Date.now() / 1000 + 1800,
        preview: {calendar: 'Personal', title: 'Planning review <img src=x onerror=document.title="xss">', start: '2026-12-20T10:00:00-08:00', end: '2026-12-20T10:30:00-08:00',
          time_zone: 'America/Los_Angeles', recurrence: [], guests: ['guest@fixture.invalid'], sends_invitations: true, location: 'Room 4', description: null, colour: 'teal'}}];
      return route.fulfill({json: {ok: true}});
    }
    if (path === '/approvals/approval-1') {
      vault.approvals = [];
      vault.activity = [
        {id: 'e2', at: Date.now() / 1000, provider: 'google_calendar', action: 'calendar.create_event', resource: 'primary', mode: 'ask', outcome: 'done', url: 'https://calendar.google.com/event?eid=1'},
        {id: 'e1', at: Date.now() / 1000 - 60, provider: 'google_calendar', action: 'calendar.read_events', resource: 'primary', mode: 'auto', outcome: 'done', url: 'javascript:document.title="xss"'}];
      return route.fulfill({json: {state: 'done', outcome: 'done', url: 'https://calendar.google.com/event?eid=1'}});
    }
    // GitHub, as the vault behaves: code access is on or off, never held for approval.
    if (path === '/github/complete') { vault.connections = [github()]; return route.fulfill({json: {connected: true}}); }
    if (path === '/github/settings') {
      if (Object.values(body.policies['github.code'] || {}).some(mode => !['off', 'auto'].includes(mode))) return route.fulfill({status: 422, json: {detail: 'github.code is off or auto'}});
      const connection = vault.connections[0];
      connection.policies = body.policies;
      for (const resource of connection.resources) resource.selected = body.resources.includes(resource.id);
      return route.fulfill({json: {ok: true}});
    }
    // Gmail: one mailbox, connected through the customer's own Google app.
    if (path === '/gmail/client') return route.fulfill({json: {saved: true}});
    if (path === '/gmail/start' && vault.startFails) { vault.startFails = false; return route.fulfill({status: 503, json: {detail: 'fixture outage'}}); }
    if (path === '/gmail/start') return route.fulfill({json: {authorize_url: 'https://accounts.google.com/o/oauth2/v2/auth?state=fixture-state'}});
    if (path === '/gmail/complete') {
      vault.connections = [{provider: 'gmail', identity: 'owner@fixture.invalid', status: 'connected', scopes: ['https://www.googleapis.com/auth/gmail.send'], version: 1, policies: {},
        resources: [{id: 'owner@fixture.invalid', name: 'owner@fixture.invalid', selected: false, status: 'ok'}]}];
      return route.fulfill({json: {connected: true}});
    }
    if (path === '/gmail/settings') { vault.connections[0].policies = body.policies; vault.connections[0].resources[0].selected = body.resources.length > 0; return route.fulfill({json: {ok: true}}); }
    if (path === '/approvals/mail-1') { vault.approvals[0].preview.google = {...vault.approvals[1].preview.google, id: 'cd'.repeat(8)}; return route.fulfill({json: {state: 'pending', outcome: null, url: null}}); }
    if (path === '/approvals/mail-2') { vault.approvals = []; return route.fulfill({json: {state: 'done', outcome: 'done', url: null}}); }
    if (path === '/google_calendar/disconnect') { vault.connections = []; return route.fulfill({json: {disconnected: true, provider_revoked: true}}); }
    return route.fulfill({status: 404, json: {detail: 'unexpected connections request ' + path}});
  });
  // The provider's consent page: approve at once and come back the way Google does.
  await page.route('https://accounts.google.com/**', route => route.fulfill({status: 302, headers: {location: web + '/dashboard?code=fixture-code&state=fixture-state'}}));
  const sent = path => calls.filter(call => call.path === path);
  // Saves are debounced and asynchronous; wait for the request itself rather than a fixed time.
  const saved = async count => {
    for (let i = 0; i < 100 && sent('/google_calendar/settings').length < count; i++) await page.waitForTimeout(100);
    assert.ok(sent('/google_calendar/settings').length >= count, `save ${count} was sent`);
  };

  await page.goto(web + '/dashboard');
  await page.getByRole('heading', {name: 'Connected services'}).waitFor();
  await page.getByRole('button', {name: 'Connect GitHub'}).click();
  await page.getByText('Unexpected sign-in address. Nothing was connected.').waitFor();
  assert.equal(new URL(page.url()).origin, web, 'an authorize address outside the allowlist must not be followed');

  assert.deepEqual(sent('/github/start').map(call => call.body), [{install: true}], 'a first GitHub connection begins at the install screen');
  // GitHub's install screen returning a code without our state: the code is never completed; a plain sign-in starts instead.
  // A link carrying a code into a tab that did not itself start at the install screen (here: one
  // that began a plain sign-in) must never start a sign-in of its own.
  await page.evaluate(() => sessionStorage.setItem('squire-oauth-provider', 'github'));
  await page.goto(web + '/dashboard?code=planted-code&installation_id=1&setup_action=install');
  await page.getByText('GitHub was not connected because the request was not approved.').waitFor();
  assert.equal(page.url(), web + '/dashboard');
  assert.equal(sent('/github/start').length, 1, 'a planted link never starts a sign-in');
  assert.equal(sent('/github/complete').length, 0);
  await page.evaluate(() => { sessionStorage.setItem('squire-oauth-provider', 'github'); sessionStorage.setItem('squire-oauth-install', '1'); });
  await page.goto(web + '/dashboard?code=unbound-code&installation_id=1&setup_action=install');
  await page.getByText('Unexpected sign-in address. Nothing was connected.').waitFor();
  assert.equal(page.url(), web + '/dashboard');
  assert.deepEqual(sent('/github/start').map(call => call.body), [{install: true}, {install: false}]);
  assert.equal(sent('/github/complete').length, 0, 'a code that came back without the state is never used');
  note('GitHub connects through the install screen, and an unbound code is discarded for a fresh sign-in');

  await page.getByRole('button', {name: 'Connect Google Calendar'}).click();
  await page.getByText('Connected as owner@fixture.invalid.').waitFor();
  assert.equal(page.url(), web + '/dashboard', 'the one-time code must leave the address bar');
  assert.deepEqual(sent('/google_calendar/complete').map(call => call.body), [{code: 'fixture-code', state: 'fixture-state'}]);
  assert.ok(sent('/google_calendar/complete')[0].csrf, 'completion carries the CSRF token');
  note('connect returns through the provider, completes once with the session, and cleans the address bar');

  // A first connection starts with everything usable switched on, without the owner saving anything.
  const everything = {'calendar.read_events': {primary: 'auto'}, 'calendar.create_event': {primary: 'auto'}, 'calendar.invite_guests': {primary: 'auto'}};
  assert.deepEqual(sent('/google_calendar/settings').map(call => call.body), [{resources: ['primary'], policies: everything}],
    'a calendar whose access was removed is not switched on');
  const permissions = page.locator('details.permissions');
  assert.equal(await permissions.getAttribute('open'), null, 'permissions start collapsed');
  await permissions.locator('> summary', {hasText: 'Permissions · 1 of 2 calendars in use'}).click();
  await page.getByText('Old team (access removed)').waitFor();
  const personal = page.locator('fieldset', {hasText: 'Personal'});
  assert.equal(await personal.getByLabel('Personal').isChecked(), true);
  assert.equal(await personal.getByLabel('Create events').isVisible(), false, 'each calendar\'s actions are collapsed too');
  await personal.locator('summary').click();
  assert.equal(await personal.getByLabel('Create events').inputValue(), 'auto');
  assert.equal(await page.getByRole('button', {name: 'Save choices'}).count(), 0, 'choices save themselves');
  note('a first connection allows everything usable and keeps the permissions folded away');

  await personal.getByLabel('Create events').selectOption({label: 'Ask me first'});
  // A background refresh carrying different data must not wipe a choice that is still being saved.
  vault.connections[0].resources[0].name = 'Renamed meanwhile';
  await page.evaluate(() => refresh());
  assert.equal(await personal.getByLabel('Create events').inputValue(), 'ask');
  vault.connections[0].resources[0].name = 'Personal';
  await page.locator('#notice', {hasText: 'Saved.'}).waitFor();
  assert.deepEqual(sent('/google_calendar/settings')[1].body, {resources: ['primary'], policies: {...everything, 'calendar.create_event': {primary: 'ask'}}});
  // The refresh redraws the form; the panels the owner opened must stay open.
  await page.evaluate(() => { document.activeElement.blur(); return refresh(); });
  assert.equal(await page.locator('fieldset', {hasText: 'Personal'}).getByLabel('Create events').inputValue(), 'ask');
  assert.equal(await page.locator('fieldset', {hasText: 'Personal'}).getByLabel('Create events').isVisible(), true, 'open panels survive a refresh');

  // Signing in again must keep what the owner chose, not reset it to "everything allowed".
  vault.connections[0].status = 'reconnect_required';
  await page.evaluate(() => { document.activeElement.blur(); return refresh(); });
  await page.getByRole('button', {name: 'Reconnect Google Calendar'}).click();
  await page.locator('#notice', {hasText: 'Google Calendar is connected.'}).waitFor();
  assert.equal(sent('/google_calendar/complete').length, 2);
  assert.equal(sent('/google_calendar/settings').length, 2, 'a reconnect sends no settings of its own');
  // Coming back from the provider reloaded the page, so the panels are folded again.
  await page.locator('details.permissions > summary').click();
  await page.locator('fieldset', {hasText: 'Personal'}).locator('summary').click();
  assert.equal(await page.locator('fieldset', {hasText: 'Personal'}).getByLabel('Create events').inputValue(), 'ask');
  note('reconnecting keeps the owner\'s existing choices');

  await page.locator('fieldset', {hasText: 'Personal'}).getByLabel('Personal').uncheck();
  await saved(3);
  assert.deepEqual(sent('/google_calendar/settings')[2].body, {resources: [], policies: {}});
  await page.evaluate(() => { document.activeElement.blur(); return refresh(); });
  await page.getByRole('button', {name: 'Use all calendars'}).click();
  await saved(4);
  assert.deepEqual(sent('/google_calendar/settings')[3].body, {resources: ['primary'], policies: everything},
    'a calendar ticked again starts fully allowed');
  note('choices save as they are made, survive a background refresh, and one button switches everything on');

  const approval = page.locator('#action-approval-list .approval');
  await approval.getByText('Invitations will be sent to every guest').waitFor();
  for (const text of ['Google Calendar: Create events', 'Personal', 'guest@fixture.invalid', 'America/Los_Angeles', '2026-12-20T10:00:00-08:00', 'Room 4', 'teal'])
    assert.ok((await approval.textContent()).includes(text), 'approval preview shows ' + text);
  assert.equal(await approval.locator('img').count(), 0, 'preview text is never parsed as HTML');
  await approval.getByRole('button', {name: 'Approve'}).click();
  await page.locator('#notice', {hasText: 'Done.'}).waitFor();
  assert.deepEqual(sent('/approvals/approval-1').map(call => call.body), [{decision: 'approve'}]);
  await approval.waitFor({state: 'detached'});
  const activity = page.locator('#activity-list li');
  await activity.first().waitFor();
  assert.match(await activity.first().textContent(), /Google Calendar · Create events · primary · approved by you · done/);
  assert.match(await activity.nth(1).textContent(), /Read events · primary · allowed automatically · done/);
  const links = page.locator('#activity-list a');
  assert.equal(await links.count(), 1, 'only https activity links are rendered');
  assert.equal(await links.getAttribute('rel'), 'noopener noreferrer');
  assert.equal(await links.getAttribute('href'), 'https://calendar.google.com/event?eid=1');
  assert.notEqual(await page.title(), 'xss');
  note('a previewed action is approved from the dashboard and appears in activity');

  page.once('dialog', dialog => dialog.accept());
  await page.getByRole('button', {name: 'Disconnect'}).click();
  await page.getByText('Google Calendar is disconnected.').waitFor();
  await page.getByRole('button', {name: 'Connect Google Calendar'}).waitFor();
  note('disconnect returns the service to not connected');

  // GitHub code access. Return from GitHub's sign-in the way a first connection does.
  await page.evaluate(() => sessionStorage.setItem('squire-oauth-provider', 'github'));
  await page.goto(web + '/dashboard?code=github-code&state=github-state');
  await page.getByText('Connected as octo-owner.').waitFor();
  const repos = {'octo-owner/site': 'auto', 'octo-org/api': 'auto'};
  assert.deepEqual(sent('/github/settings').map(call => call.body), [{resources: Object.keys(repos),
    policies: {'github.read': repos, 'github.update_issue': repos, 'github.close_issue': repos, 'github.code': repos}}], 'a first GitHub connection switches code access on');
  await page.locator('details.permissions > summary').click();
  await page.getByText('without asking first').waitFor();
  const site = page.locator('fieldset', {hasText: 'octo-owner/site'});
  await site.locator('summary').click();
  const code = site.getByLabel('Edit and merge code');
  assert.deepEqual(await code.locator('option').allTextContents(), ['Off', 'On'], 'code access has no "Ask me first"');
  assert.equal(await code.inputValue(), 'auto');
  await code.selectOption('off');
  await page.locator('#notice', {hasText: 'Saved.'}).waitFor();
  assert.deepEqual(sent('/github/settings')[1].body.policies['github.code'], {'octo-owner/site': 'off', 'octo-org/api': 'auto'});
  // A connection made before code access existed has no stored value: a repository already in use must read Off, not On.
  delete vault.connections[0].policies['github.code'];
  // The same refresh must notice that only code_pending changed.
  vault.connections[0].code_pending = [{account: 'octo-org <img src=x onerror=document.title="xss">', url: 'https://github.com/organizations/octo-org/settings/installations/1'},
    {account: 'octo-owner', url: 'https://github.com.attacker.invalid/settings'}, {account: 'octo-null', url: null}];
  await page.evaluate(() => { document.activeElement.blur(); return refresh(); });
  const waiting = page.locator('[data-provider="github"] > p', {hasText: 'GitHub is waiting for you to accept'});
  await waiting.first().waitFor();
  assert.equal(await waiting.count(), 3);
  assert.match(await waiting.first().textContent(), /code permissions for octo-org <img.*cannot edit or merge code/);
  assert.equal(await page.locator('[data-provider="github"] img').count(), 0, 'an account name is never parsed as HTML');
  assert.deepEqual(await waiting.locator('a').evaluateAll(links => links.map(link => [link.textContent, link.href, link.rel])),
    [['Review on GitHub', 'https://github.com/organizations/octo-org/settings/installations/1', 'noopener noreferrer']], 'only a github.com address becomes a link');
  assert.equal(await page.locator('fieldset', {hasText: 'octo-org/api'}).getByLabel('Edit and merge code').inputValue(), 'off', 'a missing choice shows as Off');
  assert.notEqual(await page.title(), 'xss');
  note('GitHub code access is on or off, starts on for a first connection, and pending permissions are announced');

  // Gmail: the customer brings their own Google app, so there is a short setup before the sign-in.
  const gmailCard = page.locator('[data-provider="gmail"]');
  await gmailCard.getByText('Not available yet.').waitFor(); // an agent that is not updated yet
  vault.google_client = false;
  await page.evaluate(() => { document.activeElement.blur(); return refresh(); });
  await gmailCard.locator('summary', {hasText: 'Connect Gmail'}).click();
  assert.match(await gmailCard.getByRole('link', {name: 'open Google’s setup page'}).getAttribute('href'), /^https:\/\/console\.cloud\.google\.com\/auth\/overview\/personal\?.*isAgent=true$/);
  await gmailCard.getByText(web + '/dashboard').waitFor();
  await gmailCard.getByLabel('Client ID').fill('1-a.apps.googleusercontent.com');
  // A background refresh must not wipe half-typed codes.
  vault.google_client = true;
  await page.evaluate(() => { document.activeElement.blur(); return refresh(); });
  assert.equal(await gmailCard.getByLabel('Client ID').inputValue(), '1-a.apps.googleusercontent.com');
  assert.equal(await gmailCard.getByLabel('Client secret').getAttribute('type'), 'password');
  await gmailCard.getByLabel('Client secret').fill('GOCSPX-fixture');
  // Nor may a change to another service, while that service itself must still be redrawn.
  await page.evaluate(() => { document.activeElement.blur(); return loadConnections('github'); });
  vault.connections[0].status = 'reconnect_required';
  await page.evaluate(() => { document.activeElement.blur(); return refresh(); });
  await page.getByRole('button', {name: 'Reconnect GitHub'}).waitFor();
  assert.equal(await gmailCard.getByLabel('Client secret').inputValue(), 'GOCSPX-fixture');
  for (const label of ['Read and search my email', 'Send email as me']) await gmailCard.getByLabel(label).uncheck();
  await gmailCard.getByRole('button', {name: 'Continue to Google'}).click();
  await page.getByText('Tick at least one thing').waitFor();
  assert.equal(sent('/gmail/client').length, 0);
  await gmailCard.getByLabel('Send email as me').check();
  // The codes are saved but the sign-in cannot start: what was ticked must survive to the second try.
  vault.startFails = true;
  await gmailCard.getByRole('button', {name: 'Continue to Google'}).click();
  await page.getByText('fixture outage').waitFor();
  assert.equal(await gmailCard.getByLabel('Client secret').count(), 0);
  assert.equal(await gmailCard.getByLabel('Read and search my email').isChecked(), false);
  await gmailCard.getByRole('button', {name: 'Continue to Google'}).click();
  await gmailCard.getByText('Connected as owner@fixture.invalid.').waitFor();
  await page.locator('#notice', {hasText: 'asks you before it sends any email'}).waitFor();
  assert.deepEqual(sent('/gmail/client').map(call => call.body), [{client_id: '1-a.apps.googleusercontent.com', client_secret: 'GOCSPX-fixture'}]);
  assert.deepEqual(sent('/gmail/start').map(call => call.body), Array(2).fill({install: false, access: ['send']}));
  assert.deepEqual(sent('/gmail/settings').map(call => call.body), [{resources: ['owner@fixture.invalid'],
    policies: {'gmail.read': {'owner@fixture.invalid': 'off'}, 'gmail.send': {'owner@fixture.invalid': 'ask'}}}], 'sending starts on "Ask me first", and reading stays off when Google was not asked for it');
  await gmailCard.locator('details.permissions > summary').click();
  await gmailCard.locator('fieldset summary').click();
  await gmailCard.locator('summary', {hasText: 'Change Google permissions'}).click();
  assert.equal(await gmailCard.getByLabel('Read and search my email').isChecked(), false, 'signing in again does not ask Google for more than before');
  assert.deepEqual(await gmailCard.locator('fieldset').getByLabel('Read and search email').locator('option').allTextContents(), ['Off']);
  assert.equal(await gmailCard.locator('fieldset').getByLabel('Send email').inputValue(), 'ask');
  note('Gmail connects through the customer\'s own Google app and starts by asking before each email');

  const email = {provider: 'gmail', action: 'gmail.send', resource: 'owner@fixture.invalid', state: 'pending', created_at: Date.now() / 1000, expires_at: Date.now() / 1000 + 1800};
  const letter = {from: 'owner@fixture.invalid', to: ['b@fixture.invalid'], cc: [], bcc: ['hidden@fixture.invalid'], subject: 'Hello <img src=x>', body: 'Line one\nLine two', is_reply: false};
  const question = {id: 'ab'.repeat(8), title: 'Allow Squire to use send_message?', message: '**To** b@fixture.invalid', choices: [{id: 'ALLOW_ONCE', label: 'Allow once'}, {id: 'ALLOW_TOOL_ALWAYS', label: 'Always allow'}, {id: 'DENY_ONCE', label: 'Deny'}]};
  vault.approvals = [{...email, id: 'mail-1', preview: letter}, {...email, id: 'mail-2', preview: {...letter, already_sent: true, google: question}}];
  await page.evaluate(() => refresh());
  const mails = page.locator('#action-approval-list .approval');
  await mails.nth(1).waitFor();
  for (const text of ['Gmail: Send email', 'b@fixture.invalid', 'hidden@fixture.invalid', 'Hello <img src=x>', 'Line one\nLine two', 'Starts a new conversation'])
    assert.ok((await mails.first().textContent()).includes(text), 'email preview shows ' + text);
  assert.deepEqual(await mails.first().getByRole('button').allTextContents(), ['Approve', 'Decline']);
  assert.match(await mails.nth(1).textContent(), /Careful.*may have been.*Google asksTo b@fixture\.invalid\s+Allow Squire to use send_message\?/s);
  assert.deepEqual(await mails.nth(1).getByRole('button').allTextContents(), ['Allow once', 'Always allow', 'Decline']);
  // Approving can bring a question from Google; the card stays, now with Google's own answers.
  await mails.first().getByRole('button', {name: 'Approve'}).click();
  await page.locator('#notice', {hasText: 'Google also wants your answer'}).waitFor();
  await mails.first().getByRole('button', {name: 'Allow once'}).waitFor();
  assert.deepEqual(sent('/approvals/mail-1').map(call => call.body), [{decision: 'approve'}]);
  assert.equal(await page.evaluate(() => document.activeElement.id), 'approval-mail-1', 'the owner is taken to the question');
  const onScreen = await page.locator('#notice').boundingBox();
  assert.ok(onScreen.y >= 0 && onScreen.y < page.viewportSize().height, 'the message is visible wherever the page is scrolled');
  await mails.nth(1).getByRole('button', {name: 'Always allow'}).click();
  await page.locator('#notice', {hasText: 'Done.'}).waitFor();
  assert.deepEqual(sent('/approvals/mail-2').map(call => call.body), [{decision: 'approve', choice: 'ALLOW_TOOL_ALWAYS', question: 'ab'.repeat(8)}]);
  note('an email preview shows every recipient, and Google\'s own question is answered by the owner');
  await page.unroute('**/api/v1/connections**');
  await page.unroute('https://accounts.google.com/**');
};
