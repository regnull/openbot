/** Small helpers shared by every module. */

export function normalizeShop(value: string): string {
  return value.trim().toLowerCase().replace(/^https?:\/\//, "").replace(/\/+$/, "");
}

export function parseShopList(value: string | undefined): string[] {
  if (!value) return [];
  return value
    .split(",")
    .map(normalizeShop)
    .filter((shop) => shop.length > 0 && shop.includes("."));
}

export function requireEnv(env: NodeJS.ProcessEnv, name: string): string {
  const value = env[name];
  if (!value || value.trim().length === 0) {
    throw new Error(`missing required environment variable ${name} (see env.example)`);
  }
  return value;
}

export function optionalEnv(env: NodeJS.ProcessEnv, name: string, fallback: string): string {
  const value = env[name];
  return value && value.trim().length > 0 ? value : fallback;
}

export function isLoopback(host: string): boolean {
  return ["127.0.0.1", "localhost", "::1"].includes(host);
}
