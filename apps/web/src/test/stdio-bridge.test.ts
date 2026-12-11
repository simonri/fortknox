// @vitest-environment node
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { afterAll, afterEach, describe, expect, it } from "vitest";
import { type StdioBridge, startStdioBridge } from "./stdio-bridge";

/**
 * Accounted has no tests of tests/stdio-bridge.ts; the bridges' user-agent
 * tests use it. This pins its contract with a stand-in bridge: each stdin line
 * is POSTed to the URL env, and the status and body come back as one line.
 */
const STAND_IN = `
import { createInterface } from 'node:readline'
const url = process.env.BRIDGE_URL
for await (const line of createInterface({ input: process.stdin })) {
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'content-type': 'application/json', 'x-env-keys': Object.keys(process.env).sort().join(',') },
    body: line,
  })
  process.stdout.write(JSON.stringify({ status: res.status, body: await res.text() }) + '\\n')
}
`;

const dir = mkdtempSync(path.join(tmpdir(), "stdio-bridge-"));
const script = path.join(dir, "bridge.mjs");
writeFileSync(script, STAND_IN);

let bridge: StdioBridge | undefined;

afterEach(async () => {
  await bridge?.stop();
  bridge = undefined;
});

afterAll(() => rmSync(dir, { recursive: true, force: true }));

describe("startStdioBridge", () => {
  it("answers a request with an empty JSON-RPC result and records what was forwarded", async () => {
    bridge = await startStdioBridge({
      script,
      urlEnv: "BRIDGE_URL",
      env: { API_KEY: "k" },
    });
    const line = JSON.stringify({
      jsonrpc: "2.0",
      id: 7,
      method: "ping",
      params: {},
    });

    const reply = JSON.parse(await bridge.send(line)) as {
      status: number;
      body: string;
    };

    expect(reply.status).toBe(200);
    expect(JSON.parse(reply.body)).toEqual({
      jsonrpc: "2.0",
      id: 7,
      result: {},
    });
    expect(bridge.requests).toHaveLength(1);
    expect(bridge.requests[0].body.toString("utf8")).toBe(line);
    expect(bridge.requests[0].headers["content-type"]).toBe("application/json");
  });

  it("answers a notification, or a body without an id, with 202", async () => {
    bridge = await startStdioBridge({ script, urlEnv: "BRIDGE_URL", env: {} });

    const notification = JSON.parse(
      await bridge.send(
        JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" }),
      ),
    ) as { status: number; body: string };
    const nullId = JSON.parse(
      await bridge.send(JSON.stringify({ jsonrpc: "2.0", id: null })),
    ) as {
      status: number;
    };
    const notJson = JSON.parse(await bridge.send("not json")) as {
      status: number;
    };

    expect(notification).toEqual({ status: 202, body: "" });
    expect(nullId.status).toBe(202);
    expect(notJson.status).toBe(202);
    expect(bridge.requests.map((r) => r.body.toString("utf8"))).toEqual([
      '{"jsonrpc":"2.0","method":"notifications/initialized"}',
      '{"jsonrpc":"2.0","id":null}',
      "not json",
    ]);
  });

  it("starts the bridge with exactly the given env plus the URL", async () => {
    bridge = await startStdioBridge({
      script,
      urlEnv: "BRIDGE_URL",
      env: { API_KEY: "k" },
    });

    await bridge.send("{}");

    expect(bridge.requests[0].headers["x-env-keys"]).toBe("API_KEY,BRIDGE_URL");
  });
});
