const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const html = fs.readFileSync(process.argv[2], 'utf8');
const scripts = [...html.matchAll(/<script[^>]*>([\s\S]*?)<\/script>/g)].map(match => match[1]).join('\n');
new vm.Script(scripts);
const fragment = scripts.slice(scripts.indexOf('    async function api('), scripts.indexOf('    function wait(milliseconds)'));
assert(fragment.includes('function showTikTokReconnect'));
assert(html.includes('id="publishRecovery" hidden'));
assert(html.includes('href="/api/tiktok/oauth/start">重新连接 TikTok</a>'));
const nodes = new Map();
const details = {open:false};
const context = vm.createContext({
  Error, JSON,
  document: {querySelector(id) {
    if (!nodes.has(id)) nodes.set(id, {hidden:true, disabled:false, closest:()=>details});
    return nodes.get(id);
  }},
  tiktokAccount: {configured:true, connected:true},
  publishingCreator: {privacy_level_options:['SELF_ONLY']},
  renderTikTokAccount() {}, updatePublishingAvailability() {},
});
vm.runInContext(fragment, context);
let calls = 0;
async function request(status, data, jsonError=false) {
  calls = 0;
  context.fetch = async () => {
    calls++;
    return {ok:status===200, status, json:async () => {if(jsonError) throw Error('HTML response'); return data;}};
  };
  return context.api('/api/tiktok/creator-info', {method:'POST'});
}
(async () => {
  const success = await request(200, {creator:{privacy_level_options:['SELF_ONLY']}});
  assert.deepEqual(success.creator.privacy_level_options, ['SELF_ONLY']);
  await assert.rejects(request(409, {detail:{code:'tiktok_reconnect_required',message:'请重新连接 TikTok',action:'reconnect_tiktok'}}), error => {
    assert.equal(error.status, 409);
    assert.equal(error.message, '请重新连接 TikTok');
    return error.action === 'reconnect_tiktok';
  });
  assert.equal(context.tiktokAccount.connected, false);
  assert.equal(context.publishingCreator, null);
  assert.equal(nodes.get('#publishRecovery').hidden, false);
  assert.equal(nodes.get('#confirmTikTokPublish').disabled, true);
  assert.equal(details.open, true);
  assert.equal(calls, 1, 'Authorization failures must not retry publishing');
  await assert.rejects(request(502, null, true), /已有成片保留/);
  assert.equal(calls, 1, 'Gateway failures must not resubmit mutations');
  await assert.rejects(request(422, {detail:[{loc:['body','field'],msg:'validation error'}]}), /field：validation error/);
  console.log('PASS: inline JS syntax; success data; reconnect controls; disabled stale privacy; gateway message; no automatic resubmission; validation errors');
})().catch(error => {console.error(error);process.exit(1);});
