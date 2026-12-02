// Pomerado's real MCP server. No desktop attachment or visible browser mode.
import { readFileSync, mkdirSync, writeFileSync, appendFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
const root = new URL('./', import.meta.url);
const modules = new URL('../../work/pomerado-runtime/node_modules/', root);
const privateRoot = new URL('.runtime/pomerado/', root);
process.umask(0o077);
mkdirSync(privateRoot, { recursive: true, mode: 0o700 });
const args = process.argv.slice(2);
if (args.some(arg => arg === '--headed' || arg === '--endpoint' || arg.startsWith('--endpoint='))) {
  console.error('Only isolated background execution is supported.'); process.exit(1);
}
const { Effect } = await import(new URL('effect/dist/esm/index.js', modules));
const { startMcpCli, makePomeradoMcp, prepareIntegration } = await import(new URL('pomerado/dist/typescript/src/standalone/index.js', modules));
const browser = { headless: true, callsAtOnce: 1, startupTimeoutMs: 30000, cleanupTimeoutMs: 10000 };
if (args[0] === 'serve') {
  startMcpCli(args, { browser, timeoutMs: 60000 });
} else {
  const { default: OpenAI } = await import(new URL('openai/index.mjs', modules));
  const { OpenAIProvider, setTracingDisabled } = await import(new URL('@openai/agents/dist/index.js', modules));
  const { MintFailure } = await import(new URL('pomerado/dist/typescript/src/mint/contracts.js', modules));
  const { serveStdio } = await import(new URL('@modelcontextprotocol/server/dist/stdio.mjs', modules));
  let key;
  try { key = process.env.OPENAI_API_KEY || readFileSync(new URL('openai-api-key', privateRoot), 'utf8').trim(); }
  catch { console.error('Save the API key locally before starting Pomerado.'); process.exit(1); }
  delete process.env.OPENAI_API_KEY;
  setTracingDisabled(true);
  const upstream = new OpenAIProvider({ openAIClient: new OpenAI({ apiKey: key, baseURL: 'https://api.openai.com/v1', maxRetries: 0, timeout: 60000 }), useResponses: true });
  // User chose Luna for cost. No automatic escalation to Sol.
  const generationModel = 'gpt-6-luna';
  key = undefined;
  let run;
  const event = data => {
    if (!run) return;
    appendFileSync(new URL('events.jsonl', run.directory), JSON.stringify({ at: new Date().toISOString(), ...data }) + '\n', { mode: 0o600 });
  };
  function reserve() {
    if (!run || run.calls >= run.max_calls) {
      event({ type: 'local_call_limit', calls: run?.calls });
      // Native typed failure lets Pomerado finish/report normally. Never kill it here.
      throw new MintFailure({ code: 'Unavailable', turnBudgetSpent: true });
    }
    run.calls++;
    event({ type: 'model_start', calls: run.calls });
  }
  const provider = { async getModel(name) {
    const model = await upstream.getModel(generationModel);
    const settings = request => ({ ...request, modelSettings: { ...request.modelSettings,
      reasoning: { ...request.modelSettings?.reasoning, effort: 'low' },
      maxTokens: Math.min(request.modelSettings?.maxTokens ?? 4096, 4096) } });
    const completed = response => {
      const numbers = value => typeof value === 'number' ? value : Array.isArray(value) ? value.map(numbers) : value && typeof value === 'object' ? Object.fromEntries(Object.entries(value).map(([k,v]) => [k,numbers(v)]).filter(([,v]) => v !== undefined)) : undefined;
      const usage = numbers(response?.usage ?? {});
      event({ type: 'model_completed', model: generationModel, requested_model: name, usage });
      if (response?.output) writeFileSync(new URL(`turn-${run.calls}.json`, run.directory), JSON.stringify(response.output), { mode: 0o600 });
      return response;
    };
    const failed = error => {
      if (error instanceof MintFailure) return error;
      const safe = Object.assign(new Error('OpenAI request failed.'), {
        status: Number.isInteger(error?.status) ? error.status : undefined,
        code: typeof error?.code === 'string' && /^[a-z_]{1,100}$/.test(error.code) ? error.code : undefined,
      });
      event({ type: 'model_failed', status: safe.status, code: safe.code });
      return safe;
    };
    return new Proxy(model, { get(target, prop) {
      if (prop === 'getResponse') return async request => { reserve(); try { return completed(await target.getResponse(settings(request))); } catch (e) { throw failed(e); } };
      if (prop === 'getStreamedResponse') return async function* (request) { reserve(); try { for await (const item of target.getStreamedResponse(settings(request))) { if (item.type === 'response_done') completed(item.response); yield item; } } catch (e) { throw failed(e); } };
      const value = Reflect.get(target, prop, target);
      return typeof value === 'function' ? value.bind(target) : value;
    } });
  } };
  const program = Effect.scoped(Effect.gen(function* () {
    const server = yield* makePomeradoMcp({ maxJobs: 1, waitMs: 0,
      pomerado: { browser, timeoutMs: 300000, minterProvider: provider, guardianProvider: provider, outcomeReviewerProvider: provider },
      prepare: (request, name) => Effect.gen(function* () {
        if (request.effect !== 'read') return yield* Effect.fail(new Error('Only read-only grocery integrations are supported.'));
        const id = new Date().toISOString().replace(/[:.]/g, '-');
        const directory = new URL(`runs/${id}/`, privateRoot);
        mkdirSync(directory, { recursive: true, mode: 0o700 });
        run = { directory, calls: 0, max_calls: 32 };
        event({ type: 'build_start', name, model: generationModel, max_calls: run.max_calls, max_output_tokens: 4096, timeout_seconds: 300, headless: true });
        return yield* prepareIntegration({ root: fileURLToPath(new URL('.runtime/pomerado-builds/', root)), name, request });
      }),
    });
    yield* Effect.acquireRelease(Effect.sync(() => serveStdio(() => server, { onerror: () => console.error('Pomerado MCP transport error.') })), transport => Effect.promise(() => transport.close()));
    yield* Effect.async(resume => {
      const done = () => resume(Effect.void);
      for (const name of ['end', 'close', 'error']) process.stdin.once(name, done);
      process.once('SIGINT', done); process.once('SIGTERM', done);
      return Effect.sync(() => {
        for (const name of ['end', 'close', 'error']) process.stdin.off(name, done);
        process.off('SIGINT', done); process.off('SIGTERM', done);
      });
    });
  }));
  try { await Effect.runPromise(program); }
  catch { event({ type: 'server_failed' }); console.error('Pomerado background server failed; local diagnostics retained.'); process.exitCode = 1; }
  finally { await upstream.close(); }
}
