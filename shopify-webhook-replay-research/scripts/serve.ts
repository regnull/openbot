#!/usr/bin/env node
/**
 * The capture receiver, run for real (still loopback-only).
 *
 * Starts the installable research app endpoint so Shopify can deliver signed
 * PRODUCTS_UPDATE webhooks to it. Binding is loopback by default
 * (RESEARCH_BIND_HOST); to receive real deliveries you put a tunnel in front of
 * it (see README) rather than exposing the process directly.
 *
 * Usage: npm start        # or: npm run capture
 */
import { loadConfig } from "../src/config.js";
import { AuditLog } from "../src/audit.js";
import { CaptureStore } from "../src/store.js";
import { SessionStore } from "../src/session.js";
import { startServer } from "../src/http.js";
import { createCaptureHandler } from "../src/server.js";

async function main(): Promise<void> {
  const config = loadConfig();
  const store = new CaptureStore(config.captureDbPath, config.captureSecret);
  const audit = new AuditLog(config.auditLogPath);
  const sessions = new SessionStore("data/sessions.json");

  const handler = createCaptureHandler({ config, store, audit, sessions });
  const server = await startServer(handler, { host: config.bindHost, port: config.port });

  console.log(`Shopify webhook-replay research - capture receiver (authorized research/test app)`);
  console.log(`  listening      : ${server.url} (loopback only)`);
  console.log(`  researchId     : ${config.researchId}`);
  console.log(`  mode           : ${config.mode}`);
  console.log(`  webhook target : POST ${server.url}/webhooks/shopify`);
  console.log(`  capture db     : ${config.captureDbPath}`);
  console.log(`  audit log      : ${config.auditLogPath}`);
  console.log(`  scopes         : read_products, write_products`);
  console.log(`  topics         : PRODUCTS_UPDATE`);
  console.log(`  mutation       : one variant price change + verified restore, dry-run default`);
  console.log(`\nConfigure this URL + the HMAC secret in the app's webhook settings, then send a test notification.`);
  console.log(`Press Ctrl+C to stop.`);

  const shutdown = () => {
    void server.close().then(() => {
      store.close();
      process.exit(0);
    });
  };
  process.on("SIGINT", shutdown);
  process.on("SIGTERM", shutdown);
}

main().catch((error: unknown) => {
  console.error(error instanceof Error ? error.message : String(error));
  process.exitCode = 1;
});
