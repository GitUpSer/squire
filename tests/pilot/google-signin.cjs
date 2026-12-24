// "Continue with Google" on the sign-in page. The API and Google are stood in for by browser
// routes; who may sign in is covered by apps/control-api/tests/test_google_signin.py.
const assert = require('node:assert/strict');

module.exports = async function googleSignInChecks(page, web, note) {
  const completed = [];
  let authorize = 'https://accounts.google.com.attacker.invalid/', accept = false, back = 'code=one-time&state=fixture-state', signedIn = false;
  await page.route('**/api/v1/auth/google/start', route => route.fulfill({json: {authorize_url: authorize}}));
  await page.route('**/api/v1/auth/google/complete', route => {
    completed.push(route.request().postDataJSON());
    signedIn = accept;
    return accept ? route.fulfill({json: {csrf_token: 'fixture', account_id: 'fixture'}}) : route.fulfill({status: 403, json: {detail: 'There is no Squire account for stranger@gmail.com.'}});
  });
  await page.route('**/api/v1/account', route => signedIn
    ? route.fulfill({json: {account_id: 'fixture', email: 'owner@gmail.com', csrf_token: 'fixture', setup_state: 'unlinked', pilot_enabled: false}})
    : route.fulfill({status: 401, json: {detail: 'sign in required'}}));
  await page.route('https://accounts.google.com/**', route => route.fulfill({status: 302, headers: {location: web + '/dashboard?' + back}}));
  const button = page.getByRole('button', {name: 'Continue with Google'});

  // A link carrying a code, in a tab that did not press the button, does nothing.
  await page.goto(web + '/dashboard?code=planted&state=planted');
  await button.waitFor();
  assert.equal(page.url(), web + '/dashboard');
  await button.click();
  await page.getByText('Unexpected sign-in address.').waitFor();
  assert.deepEqual(completed, []);

  authorize = 'https://accounts.google.com/o/oauth2/v2/auth?state=fixture-state';
  await button.click();
  await page.getByText('There is no Squire account for stranger@gmail.com.').waitFor();
  assert.ok(await button.isVisible(), 'a refused sign-in leaves both ways to try again');
  back = 'error=access_denied&state=fixture-state';
  await button.click();
  await page.getByText('Google did not confirm the sign-in.').waitFor();
  assert.equal(completed.length, 1);
  // Signed in from another tab meanwhile: the failure must still be said, not hidden behind that account.
  signedIn = true;
  await button.click();
  await page.getByText('Signed in as owner@gmail.com').waitFor();
  await page.getByText('Google did not confirm the sign-in.').waitFor();
  signedIn = false;
  await page.goto(web + '/dashboard');

  back = 'code=one-time&state=fixture-state'; accept = true;
  await button.click();
  await page.getByText('Signed in as owner@gmail.com').waitFor();
  assert.equal(page.url(), web + '/dashboard', 'the one-time code must leave the address bar');
  assert.deepEqual(completed[1], {code: 'one-time', state: 'fixture-state', invitation: '', claim: ''});
  assert.equal(await button.isVisible(), false);
  note('"Continue with Google" signs an owner in, and a refusal or a planted link does not');
  await page.unrouteAll();
};
