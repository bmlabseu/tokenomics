// SPDX-License-Identifier: Apache-2.0

/**
 * A tiny fetch wrapper, not a generated call surface: `schema.gen.ts` gives
 * us request/response types, but every actual call still goes through one
 * function so auth, `X-Request-ID` and error handling live in exactly one
 * place. A generated client (openapi-fetch or similar) would duplicate that
 * decision per endpoint instead of making it once.
 */

import type { paths } from "./schema.gen.js";

export interface TokenomicsClientOptions {
  /** e.g. "https://app.example.com" -- no trailing slash. */
  baseUrl: string;
  /**
   * A read API key (`al_read_...`), sent as `Authorization: Bearer <key>`.
   * Never an ingest key -- see `readApiKey` in schema.yaml -- and never
   * logged or included in an error message this client raises.
   */
  apiKey: string;
  /** Overridable for tests; defaults to the global `fetch`. */
  fetch?: typeof fetch;
}

export class TokenomicsApiError extends Error {
  constructor(
    message: string,
    public readonly status: number,
    /** Echoes the server's `X-Request-ID` (or the one this client sent) so a
     * support request can be traced back to one log line -- see
     * `backend/common/request_id.py`. */
    public readonly requestId: string | undefined,
    public readonly body: unknown,
  ) {
    super(message);
    this.name = "TokenomicsApiError";
  }
}

type Paths = paths;
type PathsWithMethod<Method extends "get" | "post" | "delete" | "patch" | "put"> = {
  [Path in keyof Paths]: Paths[Path] extends { [K in Method]: unknown } ? Path : never;
}[keyof Paths];

type JsonResponseOf<T> = T extends {
  responses: { 200: { content: { "application/json": infer R } } };
}
  ? R
  : T extends { responses: { 201: { content: { "application/json": infer R } } } }
    ? R
    : unknown;

type QueryOf<T> = T extends { parameters: { query?: infer Q } } ? Q : never;
type BodyOf<T> = T extends {
  requestBody?: { content: { "application/json": infer B } };
}
  ? B
  : never;

function requestId(): string {
  // Matches backend/common/request_id.py's `_SAFE_ID` allowlist; a v4 UUID's
  // hex form is a subset of it, so there is no need to reimplement the
  // pattern check on this side.
  return typeof crypto !== "undefined" && "randomUUID" in crypto
    ? crypto.randomUUID()
    : Math.random().toString(16).slice(2) + Date.now().toString(16);
}

function buildUrl(baseUrl: string, path: string, query?: Record<string, unknown>): string {
  const url = new URL(baseUrl.replace(/\/$/, "") + path);
  for (const [key, value] of Object.entries(query ?? {})) {
    if (value === undefined || value === null) continue;
    url.searchParams.set(key, String(value));
  }
  return url.toString();
}

/**
 * A minimal, typed client for the Tokenomics API.
 *
 * ```ts
 * const client = new TokenomicsClient({ baseUrl: "https://app.example.com", apiKey: "al_read_..." });
 * const sessions = await client.get("/api/v1/orgs/{tenant_slug}/sessions", {
 *   path: { tenant_slug: "acme" },
 * });
 * ```
 */
export class TokenomicsClient {
  private readonly baseUrl: string;
  private readonly apiKey: string;
  private readonly fetchImpl: typeof fetch;

  constructor(options: TokenomicsClientOptions) {
    this.baseUrl = options.baseUrl;
    this.apiKey = options.apiKey;
    this.fetchImpl = options.fetch ?? fetch;
  }

  async get<Path extends PathsWithMethod<"get">>(
    path: Path,
    options?: {
      path?: Record<string, string | number>;
      query?: QueryOf<Paths[Path]["get"]>;
    },
  ): Promise<JsonResponseOf<Paths[Path]["get"]>> {
    return this.request("GET", path, options?.path, options?.query, undefined) as Promise<
      JsonResponseOf<Paths[Path]["get"]>
    >;
  }

  async post<Path extends PathsWithMethod<"post">>(
    path: Path,
    options?: {
      path?: Record<string, string | number>;
      body?: BodyOf<Paths[Path]["post"]>;
    },
  ): Promise<JsonResponseOf<Paths[Path]["post"]>> {
    return this.request("POST", path, options?.path, undefined, options?.body) as Promise<
      JsonResponseOf<Paths[Path]["post"]>
    >;
  }

  async delete<Path extends PathsWithMethod<"delete">>(
    path: Path,
    options?: { path?: Record<string, string | number> },
  ): Promise<JsonResponseOf<Paths[Path]["delete"]>> {
    return this.request("DELETE", path, options?.path, undefined, undefined) as Promise<
      JsonResponseOf<Paths[Path]["delete"]>
    >;
  }

  private async request(
    method: string,
    pathTemplate: string,
    pathParams: Record<string, string | number> | undefined,
    query: Record<string, unknown> | undefined,
    body: unknown,
  ): Promise<unknown> {
    const resolvedPath = Object.entries(pathParams ?? {}).reduce(
      (acc, [key, value]) => acc.replace(`{${key}}`, encodeURIComponent(String(value))),
      pathTemplate,
    );
    const url = buildUrl(this.baseUrl, resolvedPath, query);
    const rid = requestId();

    const response = await this.fetchImpl(url, {
      method,
      headers: {
        Authorization: `Bearer ${this.apiKey}`,
        "X-Request-ID": rid,
        ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
      },
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });

    const echoedRequestId = response.headers.get("X-Request-ID") ?? rid;
    if (!response.ok) {
      let parsedBody: unknown;
      try {
        parsedBody = await response.json();
      } catch {
        parsedBody = undefined;
      }
      const detail =
        parsedBody && typeof parsedBody === "object" && "detail" in parsedBody
          ? String((parsedBody as { detail: unknown }).detail)
          : response.statusText;
      throw new TokenomicsApiError(
        `${method} ${resolvedPath} -> ${response.status}: ${detail}`,
        response.status,
        echoedRequestId,
        parsedBody,
      );
    }

    if (response.status === 204) return undefined;
    return response.json();
  }
}
