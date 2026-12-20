// Connected-services dashboard steps. The vault and the provider consent page are
// stood in for by browser routes, so this checks the page's own behaviour: the
// control-api side is covered by apps/control-api/tests/test_connections.py.
const assert = require('node:assert/strict');

module.exports = async function connectionsChecks(page, web, note) {
  const calls = [];
  const vault = {available: true, connections: [], approvals: [], activity: [],
    providers: {google_calendar: {configured: true}, github: {configured: true, install_url: 'https://github.com/apps/squire-fixture/installations/new'}}};
  const calendar = () => ({provider: 'google_calendar', identity: 'owner@fixture.invalid', status: 'connected', scopes: [], version: 1, policies: {},
    resources: [{id: 'primary', name: 'Personal', selected: false, status: 'ok'}, {id: 'old', name: 'Old team', selected: false, status: 'access_removed'}]});
  await page.route('**/api/v1/connections**', async route => {
    const request = route.request(), path = new URL(request.url()).pathname.split('/api/v1/connections')[1];
    const body = request.method() === 'POST' ? request.postDataJSON() : undefined;
    calls.push({path, body, csrf: request.headers()['x-csrf-token']});
    if (path === '') return route.fulfill({json: vault});
    if (path === '/google_calendar/start') return route.fulfill({json: {authorize_url: 'https://accounts.google.com/o/oauth2/v2/auth?state=fixture-state'}});
    if (path === '/github/start') return route.fulfill({json: {authorize_url: 'https://github.com.attacker.invalid/login/oauth/authorize'}});
    if (path === '/google_calendar/complete') { vault.connections = [calendar()]; return route.fulfill({json: {connected: true}}); }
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
    if (path === '/google_calendar/disconnect') { vault.connections = []; return route.fulfill({json: {disconnected: true, provider_revoked: true}}); }
    return route.fulfill({status: 404, json: {detail: 'unexpected connections request ' + path}});
  });
  // The provider's consent page: approve at once and come back the way Google does.
  await page.route('https://accounts.google.com/**', route => route.fulfill({status: 302, headers: {location: web + '/dashboard?code=fixture-code&state=fixture-state'}}));
  const sent = path => calls.filter(call => call.path === path);

  await page.goto(web + '/dashboard');
  await page.getByRole('heading', {name: 'Connected services'}).waitFor();
  await page.getByRole('button', {name: 'Connect GitHub'}).click();
  await page.getByText('Unexpected sign-in address. Nothing was connected.').waitFor();
  assert.equal(new URL(page.url()).origin, web, 'an authorize address outside the allowlist must not be followed');

  await page.getByRole('button', {name: 'Connect Google Calendar'}).click();
  await page.getByText('Connected as owner@fixture.invalid.').waitFor();
  assert.equal(page.url(), web + '/dashboard', 'the one-time code must leave the address bar');
  assert.deepEqual(sent('/google_calendar/complete').map(call => call.body), [{code: 'fixture-code', state: 'fixture-state'}]);
  assert.ok(sent('/google_calendar/complete')[0].csrf, 'completion carries the CSRF token');
  await page.getByText('Old team (access removed)').waitFor();
  note('connect returns through the provider, completes once with the session, and cleans the address bar');

  const personal = page.locator('fieldset', {hasText: 'Personal'});
  assert.equal(await personal.getByLabel('Create events').isVisible(), false, 'actions appear only for a ticked calendar');
  await personal.getByLabel('Personal').check();
  assert.equal(await personal.getByLabel('Create events').inputValue(), 'off', 'every action starts Off');
  await personal.getByLabel('Create events').selectOption({label: 'Ask me first (recommended)'});
  // A background refresh carrying different data must not wipe unsaved choices.
  vault.connections[0].resources[0].name = 'Renamed meanwhile';
  await page.evaluate(() => refresh());
  assert.equal(await personal.getByLabel('Create events').inputValue(), 'ask');
  vault.connections[0].resources[0].name = 'Personal';
  await page.getByRole('button', {name: 'Save choices'}).click();
  await page.getByText('Your Google Calendar choices are saved.').waitFor();
  assert.deepEqual(sent('/google_calendar/settings')[0].body, {resources: ['primary'],
    policies: {'calendar.read_events': {primary: 'off'}, 'calendar.create_event': {primary: 'ask'}, 'calendar.invite_guests': {primary: 'off'}}});
  assert.equal(await page.locator('fieldset', {hasText: 'Personal'}).getByLabel('Create events').inputValue(), 'ask');
  note('permission choices survive a background refresh and are saved as a full replacement');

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
  await page.unroute('**/api/v1/connections**');
  await page.unroute('https://accounts.google.com/**');
};
