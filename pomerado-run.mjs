// Run an already reviewed artifact in an isolated background browser. No model.
import { createInterface } from 'node:readline';
const modules = new URL('../../work/pomerado-runtime/node_modules/', import.meta.url);
delete process.env.OPENAI_API_KEY;
const { Effect } = await import(new URL('effect/dist/esm/index.js', modules));
const { createPomerado, readArtifact } = await import(new URL('pomerado/dist/typescript/src/standalone/index.js', modules));
const lines = createInterface({ input: process.stdin });
let raw = '';
for await (const line of lines) { raw += line; if (raw.length > 10000) process.exit(2); }
const input = JSON.parse(raw);
const program = Effect.scoped(Effect.gen(function* () {
  const artifact = yield* readArtifact(process.argv[2]);
  const runtime = yield* createPomerado({
    browser: { headless: true, callsAtOnce: 1, startupTimeoutMs: 20000, cleanupTimeoutMs: 10000 },
    timeoutMs: 60000,
    ask: () => Effect.fail(new Error('Background connector requires server-side authentication.')),
  });
  return yield* runtime.run(artifact, { effect: 'read', url: input.url, intent: input.intent,
    input: { query: input.query, delivery_address: input.delivery_address } });
})).pipe(Effect.timeout('60 seconds'));
const cancel = Effect.runCallback(program, { onExit: result => {
  if (result._tag === 'Success') process.stdout.write(JSON.stringify(result.value));
  else { process.stderr.write('Background artifact failed; no desktop fallback.\n'); process.exitCode = 1; }
} });
process.once('SIGTERM', cancel);
process.once('SIGINT', cancel);
