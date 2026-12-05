import { performance } from 'node:perf_hooks';
import { setTimeout as delay } from 'node:timers/promises';
import { pathToFileURL } from 'node:url';

export async function waitForWorker({ url, probe, running, timeout = 45_000 }) {
  const deadline = performance.now() + timeout;
  let detail = 'worker exited before the first probe';

  while (running() && performance.now() < deadline) {
    try {
      detail = await probe(Math.max(1, Math.min(2_000, Math.ceil(deadline - performance.now()))));
      if (detail === null) return;
    } catch (error) {
      detail = error.cause?.message ?? error.message;
    }
    await delay(250);
  }

  throw new Error(`Worker ${running() ? 'readiness timed out' : 'exited'} at ${url} (${detail})`);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const [, , url, pid, revision] = process.argv;
  await waitForWorker({
    url,
    running() {
      try {
        process.kill(Number(pid), 0);
        return true;
      } catch (error) {
        if (error.code === 'ESRCH') return false;
        throw error;
      }
    },
    async probe(timeout) {
      const response = await fetch(url, {
        headers: { accept: 'text/html' },
        signal: AbortSignal.timeout(timeout),
        redirect: 'manual',
      });
      await response.body?.cancel();
      if (!response.ok) return `HTTP ${response.status}`;
      if (revision && response.headers.get('x-app-revision') !== revision) return 'unexpected revision';
      return null;
    },
  });
}
