/**
 * A tiny HTTP surface shared by the capture server and the E2E: raw body
 * access is mandatory for HMAC, and Node's built-in server gives it to us
 * without a framework dependency.
 */
import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http";
import type { AddressInfo } from "node:net";

export interface RawRequest {
  method: string;
  path: string;
  headers: Record<string, string>;
  rawBody: string;
}

export type Handler = (request: RawRequest) => Promise<HttpResult>;

export interface HttpResult {
  status: number;
  body: unknown;
  headers?: Record<string, string>;
}

export function readRawBody(request: IncomingMessage, limitBytes = 1_000_000): Promise<string> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = [];
    let size = 0;
    request.on("data", (chunk: Buffer) => {
      size += chunk.length;
      if (size > limitBytes) {
        reject(new Error(`request body exceeds ${limitBytes} bytes`));
        request.destroy();
        return;
      }
      chunks.push(chunk);
    });
    request.on("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
    request.on("error", reject);
  });
}

function normalizeHeaders(raw: IncomingMessage): Record<string, string> {
  const headers: Record<string, string> = {};
  for (const [key, value] of Object.entries(raw.headers)) {
    if (typeof value === "string") headers[key.toLowerCase()] = value;
    else if (Array.isArray(value)) headers[key.toLowerCase()] = value.join(",");
  }
  return headers;
}

export async function startServer(
  handler: Handler,
  options: { host: string; port: number },
): Promise<{ server: Server; url: string; close: () => Promise<void> }> {
  const server = createServer((req: IncomingMessage, res: ServerResponse) => {
    void (async () => {
      try {
        const rawBody = await readRawBody(req);
        const result = await handler({
          method: req.method ?? "GET",
          path: new URL(req.url ?? "/", "http://localhost").pathname,
          headers: normalizeHeaders(req),
          rawBody,
        });
        res.writeHead(result.status, { "content-type": "application/json", ...result.headers });
        res.end(JSON.stringify(result.body));
      } catch (error) {
        res.writeHead(500, { "content-type": "application/json" });
        res.end(JSON.stringify({ error: error instanceof Error ? error.message : "internal error" }));
      }
    })();
  });

  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(options.port, options.host, () => resolve());
  });
  const address = server.address() as AddressInfo;
  const host = options.host === "::1" ? "[::1]" : options.host;

  return {
    server,
    url: `http://${host}:${address.port}`,
    close: () =>
      new Promise<void>((resolve, reject) => {
        server.close((error) => (error ? reject(error) : resolve()));
      }),
  };
}
