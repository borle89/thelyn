const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');

(async () => {
  const script = fs.readFileSync(process.argv[2], 'utf8');
  const handlers = {}, requests = [];
  let permissions = 0, subscriptions = 0, unsubscribes = 0, current = null, grant = true;
  const endpoint = 'https://push.invalid/fixture';
  const subscription = {
    endpoint,
    toJSON() { return {endpoint, keys: {auth:'fixture', p256dh:'fixture'}}; },
    async unsubscribe() { unsubscribes++; current = null; return true; }
  };
  const button = name => ({disabled: true, addEventListener(type, cb) { handlers[name+type] = cb; }});
  const enable = button('enable'), disable = button('disable'), status = {};
  const panel = {dataset: {key:'AQID', csrf:'fixture-csrf', language:'de',
    enabled:'enabled', disabled:'disabled', denied:'denied', unsupported:'unsupported',
    error:'error', working:'working'}};
  const context = {
    window: {isSecureContext:true, PushManager:{}, Notification:{}},
    navigator: {serviceWorker:{async getRegistration() { return {active:true,
      pushManager:{async getSubscription() { return current; }, async subscribe(options) {
        subscriptions++; assert.equal(options.userVisibleOnly, true);
        assert.equal(Array.from(options.applicationServerKey).join(','), '1,2,3');
        current = subscription; return subscription;
      }}
    }; }}},
    document: {getElementById(id) { return {'web-push':panel, 'push-enable':enable,
      'push-disable':disable, 'push-status':status}[id]; }},
    Notification: {permission:'default', async requestPermission() {
      permissions++; return grant ? 'granted' : 'denied';
    }},
    atob,
    async fetch(url, opts) { const data = JSON.parse(opts.body); requests.push([url, data]); return {ok:true, async json() { return {subscribed: data.action === 'subscribe'}; }}; }
  };
  vm.runInNewContext(script, context);
  assert.equal(permissions, 0); assert.equal(subscriptions, 0); assert.equal(requests.length, 0);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(enable.disabled, false); assert.equal(disable.disabled, true); assert.equal(status.textContent, 'disabled');
  await handlers.enableclick();
  assert.equal(permissions, 1); assert.equal(subscriptions, 1); assert.equal(status.textContent, 'enabled');
  assert.equal(enable.disabled, true); assert.equal(disable.disabled, false);
  assert.equal(requests[0][0], '/operator/web-push');
  assert.equal(requests[0][1].action, 'subscribe');
  assert.equal(requests[0][1].csrf, 'fixture-csrf');
  assert.equal(requests[0][1].language, 'de');
  await handlers.disableclick();
  assert.equal(unsubscribes, 1);
  assert.equal(requests[1][1].action, 'unsubscribe');
  assert.equal(requests[1][1].endpoint, endpoint);
  assert.equal(status.textContent, 'disabled');
  assert.equal(enable.disabled, false); assert.equal(disable.disabled, true);
  grant = false;
  await handlers.enableclick();
  assert.equal(permissions, 2); assert.equal(subscriptions, 1); assert.equal(requests.length, 2);
  assert.equal(status.textContent, 'denied');
})().catch(err => { console.error(err); process.exitCode = 1; });
