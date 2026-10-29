const test = require('node:test');
const assert = require('node:assert/strict');
const {waitForReady} = require('../java-gateway/src/main/resources/static/connection.js');

test('warm service uses one credential-free GET and does not start a model request', async () => {
  const calls = [];
  const result = await waitForReady({fetchImpl:async (...args) => { calls.push(args); return {status:200}; }});
  assert.equal(result.attempts, 1);
  assert.equal(calls.length, 1);
  assert.equal(calls[0][0], '/health');
  assert.equal(calls[0][1].method, 'GET');
  assert.equal(calls[0][1].credentials, 'omit');
  assert.equal(calls[0][1].headers, undefined);
  assert.equal(calls[0][1].body, undefined);
  assert.equal(calls[0][1].redirect, 'error');
});

test('temporary host failures recover with bounded health requests only', async () => {
  const codes = [503, 502, 200], seen = [], progress = [];
  const result = await waitForReady({retryMs:0, onProgress:row=>progress.push(row),
    fetchImpl:async (path, options)=>{ seen.push([path, options.method]); return {status:codes.shift()}; }});
  assert.equal(result.attempts, 3);
  assert.deepEqual(seen, [['/health','GET'],['/health','GET'],['/health','GET']]);
  assert.equal(progress.length, 3);
});

test('five failed health requests stop without entering an unbounded keepalive', async () => {
  let calls = 0;
  await assert.rejects(waitForReady({retryMs:0,fetchImpl:async ()=>{calls++;return {status:503};}}), /未就绪/);
  assert.equal(calls, 5);
});

test('deadline stops retries even when fewer than five attempts ran', async () => {
  let clock = 0, calls = 0;
  await assert.rejects(waitForReady({maxWaitMs:10,now:()=>clock,retryMs:0,
    fetchImpl:async ()=>{calls++;clock=11;return {status:503};}}), /未就绪/);
  assert.equal(calls, 1);
});

test('permanent health response does not retry', async () => {
  let calls = 0;
  await assert.rejects(waitForReady({fetchImpl:async ()=>{calls++;return {status:403};}}), /健康检查未通过/);
  assert.equal(calls, 1);
});

test('cancel before connection sends no request', async () => {
  const controller = new AbortController(); controller.abort(); let calls = 0;
  await assert.rejects(waitForReady({signal:controller.signal,fetchImpl:async ()=>{calls++;}}), {name:'AbortError'});
  assert.equal(calls, 0);
});

test('logout cancellation aborts an in-flight health request without retry', async () => {
  const controller = new AbortController(); let receivedSignal, calls = 0;
  const pending = waitForReady({signal:controller.signal,fetchImpl:async (_,options)=>{
    calls++; receivedSignal=options.signal; return new Promise(()=>{});
  }});
  controller.abort();
  await assert.rejects(pending, {name:'AbortError'});
  assert.equal(receivedSignal.aborted, true);
  assert.equal(calls, 1);
});

test('a non-responsive fetch is bounded even if it ignores the abort signal', async () => {
  let clock=0, calls=0;
  await assert.rejects(waitForReady({attemptMs:1,maxWaitMs:10,now:()=>clock,retryMs:0,
    fetchImpl:async ()=>{calls++; clock=11; return new Promise(()=>{});}}), /未就绪/);
  assert.equal(calls, 1);
});
