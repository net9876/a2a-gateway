// Test caller on the JavaScript A2A SDK: node caller.mjs <card URL> <binding> <version>
// Calls one agent through the gateway and prints what the SDK understood as JSON.
// INTEROP_TOKEN: the caller's access token. "auto auto" lets the SDK pick the interface.
import { randomUUID } from 'node:crypto';
import { Role, SendMessageRequest, taskStateToJSON } from '@a2a-js/sdk';
import {
  ClientFactory,
  DefaultAgentCardResolver,
  JsonRpcTransportFactory,
  RestTransportFactory,
} from '@a2a-js/sdk/client';

const [cardUrl, binding, version] = process.argv.slice(2);
const fetchImpl = (input, init) => {
  const headers = new Headers(init?.headers);
  headers.set('Authorization', `Bearer ${process.env.INTEROP_TOKEN}`);
  return fetch(input, { ...init, headers });
};

const url = new URL(cardUrl);
const card = await new DefaultAgentCardResolver({ fetchImpl }).resolve(url.origin, url.pathname);
const offered = card.supportedInterfaces.map((i) => `${i.protocolBinding} ${i.protocolVersion}`);
if (binding !== 'auto') {
  card.supportedInterfaces = card.supportedInterfaces.filter(
    (i) => i.protocolBinding === binding && i.protocolVersion === version,
  );
}
const client = await new ClientFactory({
  transports: [
    new JsonRpcTransportFactory({ fetchImpl, legacyCompat: { enabled: true } }),
    new RestTransportFactory({ fetchImpl }),
  ],
}).createFromAgentCard(card);

const message = (text, ids = {}, configuration = undefined) =>
  SendMessageRequest.fromJSON({
    message: { messageId: randomUUID(), role: 'ROLE_USER', parts: [{ text }], ...ids },
    ...(configuration ? { configuration } : {}),
  });
const state = (task) => taskStateToJSON(task.status.state).replace('TASK_STATE_', '').toLowerCase();
const textOf = (parts) => parts.map((p) => (p.content?.$case === 'text' ? p.content.value : '')).join('');
const task = (t) => ({ state: state(t), text: (t.artifacts ?? []).map((a) => textOf(a.parts)).join('') });
const failure = async (call) => {
  try {
    await call();
    return 'no error';
  } catch (e) {
    return e.constructor.name.replace(/^(JsonRpc|Rest)/, '').replace(/Error$/, '');
  }
};

const out = { offered };
const sent = await client.sendMessage(message('one'));
out.send = task(sent);
out.get = task(await client.getTask({ tenant: '', id: sent.id, historyLength: undefined }));

out.stream = { states: [], text: '' };
for await (const event of client.sendMessageStream(message('two'))) {
  const { $case, value } = event.payload;
  if ($case === 'task') out.stream.states.push(state(value));
  if ($case === 'statusUpdate') out.stream.states.push(state(value));
  if ($case === 'artifactUpdate') out.stream.text += textOf(value.artifact.parts);
}

const held = await client.sendMessage(message('hold a'));
out.hold = task(held).state;
out.resume = task(await client.sendMessage(message('three', { taskId: held.id, contextId: held.contextId })));
const second = await client.sendMessage(message('hold b'));
out.cancel = task(await client.cancelTask({ tenant: '', id: second.id, metadata: undefined })).state;

out.unknown_task = await failure(() =>
  client.getTask({ tenant: '', id: 'no-such-task', historyLength: undefined }),
);
out.push = await failure(() =>
  client.sendMessage(
    message('x', {}, { taskPushNotificationConfig: { url: 'https://example.invalid/hook' } }),
  ),
);
if (client.protocolVersion !== '0.3') {
  const listed = await client.listTasks({ tenant: '', contextId: sent.contextId, pageToken: '', status: 0 });
  out.list = listed.tasks.map((t) => t.id === sent.id);
}
console.log(JSON.stringify(out));
