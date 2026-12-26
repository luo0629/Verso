import { createApp } from './server/app.js';

const index = process.argv.indexOf('--port');
const port = Number(index >= 0 ? process.argv[index + 1] : (process.env.PORT ?? 8090));
const app = createApp({
  apiUrl: process.env.VERSO_API_URL ?? 'http://backend:8000',
  secret: process.env.VERSO_INTERNAL_HARNESS_SECRET ?? '',
  redisUrl: process.env.VERSO_REDIS_URL,
});
app.server.listen(port, process.env.VERSO_HARNESS_HOST ?? '0.0.0.0', () => {
  const address = app.server.address();
  if (address && typeof address === 'object')
    console.log(JSON.stringify({ ready: true, port: address.port }));
});
let stopping = false;
function stop() {
  if (!stopping) {
    stopping = true;
    void app.close().catch(() => {
      process.exitCode = 1;
    });
  }
}
process.once('SIGTERM', stop);
process.once('SIGINT', stop);
