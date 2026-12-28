// Isolated JS execution of the actual served worker and install script.
// No browser permissions, network, live notification or operator actions.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');

(async () => {
  const origin = 'https://thelyn.invalid';
  const events = {};
  const notifications = [], urls = [], focused = [];
  let online = false, tokenOK = false, decisionStatus = 200;
  const decisions = [];
  let skippedWaiting = 0, claimed = 0;
  const getEvent = (request) => ({request, respondWith(promise) { this.promise = promise; }});
  const self = {
    location: {origin},
    addEventListener(type, cb) { events[type] = cb; },
    async skipWaiting() { skippedWaiting++; },
    registration: {async showNotification(title, options) { notifications.push({title, options}); }},
    clients: {
      async claim() { claimed++; },
      async matchAll() { return [{url: 'https://foreign.invalid/', navigate() { throw Error('foreign client'); }}]; },
      async openWindow(url) { urls.push(url); }
    }
  };
  vm.runInNewContext(fs.readFileSync(process.argv[2], 'utf8'), {
    self, URL, Response,
    fetch: async (url, opts) => {
      if (!online) throw Error('offline');
      if (url === '/operator/web-push/decision-token') return tokenOK
        ? new Response(JSON.stringify({csrf:'csrf-fixture'}), {status:200}) : new Response('', {status:401});
      if (url === '/operator/approvals' && opts?.method === 'POST') {
        decisions.push(Object.fromEntries(opts.body)); return new Response('', {status:decisionStatus});
      }
      return new Response('fresh', {status: 200});
    }, URLSearchParams,
  });
  for (const [type, count] of [['install', () => skippedWaiting], ['activate', () => claimed]]) {
    const lifecycle = {waitUntil(promise) { this.promise = promise; }};
    events[type](lifecycle); await lifecycle.promise; assert.equal(count(), 1);
  }
  const start = () => getEvent({url: origin + '/', method: 'GET', mode: 'navigate'});
  const request = start(); events.fetch(request);
  const offline = await request.promise;
  assert.equal(offline.status, 503);
  assert.equal(offline.headers.get('Cache-Control'), 'no-store');
  assert.match(await offline.text(), /Thelyn is unreachable/);
  online = true;
  const fresh = start(); events.fetch(fresh);
  assert.equal(await (await fresh.promise).text(), 'fresh');
  for (const [path, method, mode] of [
    ['/operator/approvals', 'GET', 'navigate'], ['/oidc/login', 'GET', 'navigate'],
    ['/oidc/callback?code=secret-placeholder', 'GET', 'navigate'],
    ['/setup', 'GET', 'navigate'], ['/', 'POST', 'navigate'], ['/api/read', 'GET', 'cors']
  ]) {
    const event = getEvent({url: origin + path, method, mode});
    events.fetch(event); assert.equal(event.promise, undefined);
  }
  const push = (payload) => ({data: {json: () => payload}, waitUntil(promise) { this.promise = promise; }});
  const unexpected = push({type: 'arbitrary', body: 'secret-placeholder'});
  events.push(unexpected); assert.equal(unexpected.promise, undefined);
  const notice = push({type: 'approval_request', language: 'de', body: 'secret-placeholder',
                       url: 'https://foreign.invalid/'});
  events.push(notice); await notice.promise;
  assert.equal(notifications.length, 1);
  assert.equal(notifications[0].title, 'Unbekannter Client');
  assert.match(notifications[0].options.body, /Ziel/);
  assert.doesNotMatch(JSON.stringify(notifications), /secret-placeholder|foreign.invalid/);
  let closed = false;
  const click = {
    notification: {data: {type: 'approval_request', url: 'https://foreign.invalid/'}, close() { closed = true; }},
    waitUntil(promise) { this.promise = promise; },
  };
  events.notificationclick(click); await click.promise;
  assert.equal(closed, true);
  assert.deepEqual(urls, [origin + '/operator/approvals']);
  self.clients.matchAll = async () => [{
    url: origin + '/',
    async navigate(url) { urls.push(url); return {async focus() { focused.push(true); }}; }
  }];
  events.notificationclick(click); await click.promise;
  assert.deepEqual(focused, [true]);
  assert.deepEqual(urls, [origin + '/operator/approvals', origin + '/operator/approvals']);
  const job = 'a'.repeat(32);
  const specific = push({type: 'approval_request', job_id: job, language: 'en'});
  events.push(specific); await specific.promise;
  assert.equal(notifications[1].options.tag, 'thelyn-approval-' + job);
  click.notification.data = notifications[1].options.data;
  events.notificationclick(click); await click.promise;
  assert.equal(urls.at(-1), origin + '/pwa/approval-return#approval-' + job);
  assert.equal(notifications[1].options.actions.length, 2);
  tokenOK = true; click.action = 'approve';
  events.notificationclick(click); await click.promise;
  assert.deepEqual(decisions[0], {csrf:'csrf-fixture', command:'decide', job_id:job, decision:'approve'});
  click.action = 'deny'; events.notificationclick(click); await click.promise;
  assert.equal(decisions[1].decision, 'deny');
  decisionStatus = 409; events.notificationclick(click); await click.promise;
  assert.equal(urls.at(-1), origin + '/pwa/approval-return#approval-' + job);
  decisionStatus = 401; events.notificationclick(click); await click.promise;
  assert.equal(urls.at(-1), origin + '/pwa/approval-return#approval-' + job);
  tokenOK = false; events.notificationclick(click); await click.promise;
  assert.equal(urls.at(-1), origin + '/pwa/approval-return#approval-' + job);
  click.action = '';
  click.notification.data = {type: 'approval_request', job_id: 'https://foreign.invalid/'};
  events.notificationclick(click); await click.promise;
  assert.equal(urls.at(-1), origin + '/operator/approvals');

  const installEvents = {}, buttonEvents = {}, registrations = [];
  let updates = 0;
  const button = {hidden: true, addEventListener: (type, cb) => { buttonEvents[type] = cb; }};
  const context = {
    window: {isSecureContext: true, addEventListener: (type, cb) => { installEvents[type] = cb; }},
    navigator: {serviceWorker: {async register(path, opts) { registrations.push([path, opts.scope, opts.updateViaCache]); return {async update() { updates++; }}; }}},
    document: {getElementById: () => button},
  };
  const script = fs.readFileSync(process.argv[3], 'utf8');
  vm.runInNewContext(script, context);
  await Promise.resolve();
  assert.deepEqual(registrations, [['/service-worker.js', '/', 'none']]);
  assert.equal(updates, 1);
  let prompted = 0, prevent = false;
  installEvents.beforeinstallprompt({preventDefault() { prevent = true; }, async prompt() { prompted++; }});
  assert.equal(prevent, true); assert.equal(button.hidden, false); assert.equal(prompted, 0);
  await buttonEvents.click(); assert.equal(prompted, 1); assert.equal(button.hidden, true);
  await buttonEvents.click(); assert.equal(prompted, 1);
  context.window.isSecureContext = false;
  vm.runInNewContext(script, context); assert.equal(registrations.length, 1);
})().catch(err => { console.error(err); process.exitCode = 1; });
