// Test agent on the JavaScript A2A SDK: node agent.mjs <port> <binding> <version>
// "hold ..." waits for input, anything else is echoed as an artifact (like examples/echo_agent.py).
// INTEROP_CARD_KEY: private key (PKCS#8, base64) the card is signed with.
import { createPrivateKey, randomUUID } from 'node:crypto';
import { AgentCard, generateAgentCardSignature, Role, TaskState } from '@a2a-js/sdk';
import { AgentEvent, DefaultRequestHandler, InMemoryTaskStore } from '@a2a-js/sdk/server';
import { agentCardHandler, jsonRpcHandler, restHandler, UserBuilder } from '@a2a-js/sdk/server/express';
import express from 'express';

const [port, binding, version] = process.argv.slice(2);
const legacy = version === '0.3';
const text = (value) => ({ content: { $case: 'text', value }, filename: '', mediaType: 'text/plain' });

class EchoExecutor {
  async execute(ctx, bus) {
    const { taskId, contextId, userMessage } = ctx;
    const status = (state, message) =>
      bus.publish(
        AgentEvent.statusUpdate({
          taskId,
          contextId,
          status: { state, message, timestamp: new Date().toISOString() },
        }),
      );
    const input = userMessage.parts.map((p) => (p.content?.$case === 'text' ? p.content.value : '')).join('');
    bus.publish(
      AgentEvent.task(
        ctx.task ?? {
          id: taskId,
          contextId,
          status: { state: TaskState.TASK_STATE_SUBMITTED, timestamp: new Date().toISOString() },
          artifacts: [],
          history: [userMessage],
        },
      ),
    );
    status(TaskState.TASK_STATE_WORKING);
    if (input.startsWith('hold')) {
      status(TaskState.TASK_STATE_INPUT_REQUIRED, {
        messageId: randomUUID(),
        role: Role.ROLE_AGENT,
        taskId,
        contextId,
        parts: [text('Waiting for more input.')],
        extensions: [],
        referenceTaskIds: [],
      });
      return;
    }
    bus.publish(
      AgentEvent.artifactUpdate({
        taskId,
        contextId,
        artifact: { artifactId: randomUUID(), name: 'echo', description: '', parts: [text(`echo: ${input}`)], extensions: [] },
        append: false,
        lastChunk: true,
      }),
    );
    status(TaskState.TASK_STATE_COMPLETED);
  }

  async cancelTask(taskId, bus) {
    bus.publish(
      AgentEvent.statusUpdate({
        taskId,
        contextId: '',
        status: { state: TaskState.TASK_STATE_CANCELED, timestamp: new Date().toISOString() },
      }),
    );
  }
}

let card = AgentCard.fromJSON({
  name: `JavaScript echo (${binding} ${version})`,
  description: 'Interoperability test agent',
  version: '1.0.0',
  supportedInterfaces: [{ url: `http://127.0.0.1:${port}/`, protocolBinding: binding, protocolVersion: version }],
  capabilities: { streaming: true },
  defaultInputModes: ['text/plain'],
  defaultOutputModes: ['text/plain'],
  skills: [{ id: 'echo', name: 'Echo', description: 'Echo the text back', tags: ['test'] }],
});
if (process.env.INTEROP_CARD_KEY) {
  const key = createPrivateKey({
    key: Buffer.from(process.env.INTEROP_CARD_KEY, 'base64'),
    format: 'der',
    type: 'pkcs8',
  });
  card = await generateAgentCardSignature(key, { alg: 'ES256', kid: 'interop', typ: 'JOSE' })(card);
}

const requestHandler = new DefaultRequestHandler(card, new InMemoryTaskStore(), new EchoExecutor());
const options = {
  requestHandler,
  userBuilder: UserBuilder.noAuthentication,
  ...(legacy ? { legacyCompat: { enabled: true } } : {}),
};
const app = express();
app.use('/.well-known/agent-card.json', agentCardHandler({ agentCardProvider: requestHandler }));
app.use('/', binding === 'JSONRPC' ? jsonRpcHandler(options) : restHandler(options));
app.listen(Number(port), '127.0.0.1', () => console.log('ready'));
