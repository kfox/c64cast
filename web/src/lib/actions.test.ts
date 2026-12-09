import { beforeEach, describe, expect, it, vi } from "vitest";

import { launch, launchIsUp, PreflightRefused } from "./actions";
import { api } from "./api";
import type { Console } from "./console.svelte";
import type { SessionState, SessionStatus, ValidationReport } from "./types";

vi.mock("./api", () => ({ api: { checkConfig: vi.fn(), start: vi.fn(), switch: vi.fn() } }));

const session = (state: SessionState, generation: number) =>
  ({ state, generation }) as SessionStatus;

const consoleWith = (status: SessionStatus) =>
  ({ session: status, launchedGeneration: null, launchProblem: null }) as unknown as Console;

const report = (ok: boolean) => ({ ok, error: ok ? null : "no such display" }) as ValidationReport;

beforeEach(() => void vi.resetAllMocks());

describe("launch over a running show", () => {
  it("is not up while the check is still out, nor once it refuses", async () => {
    const host = consoleWith(session("running", 4));
    let answer: (r: ValidationReport) => void = () => {};
    vi.mocked(api.checkConfig).mockReturnValue(new Promise((resolve) => (answer = resolve)));

    const launching = launch(host, "shows/bad.toml");
    expect(launchIsUp(host)).toBe(false);
    answer(report(false));

    await expect(launching).rejects.toBeInstanceOf(PreflightRefused);
    expect(launchIsUp(host)).toBe(false);
    expect(api.switch).not.toHaveBeenCalled();
  });

  it("is up when the new show runs, not while the old one still does", async () => {
    const host = consoleWith(session("running", 4));
    vi.mocked(api.checkConfig).mockResolvedValue(report(true));
    vi.mocked(api.switch).mockResolvedValue({ generation: 5 });

    await launch(host, "shows/good.toml");

    expect(launchIsUp(host)).toBe(false);
    host.session = session("starting", 5);
    expect(launchIsUp(host)).toBe(false);
    host.session = session("running", 5);
    expect(launchIsUp(host)).toBe(true);
  });

  it("is not up when the host refuses the switch itself", async () => {
    const host = consoleWith(session("running", 4));
    vi.mocked(api.checkConfig).mockResolvedValue(report(true));
    vi.mocked(api.switch).mockRejectedValue(new Error("409"));

    await expect(launch(host, "shows/good.toml")).rejects.toThrow("409");
    expect(launchIsUp(host)).toBe(false);
  });
});

describe("launch on an idle host", () => {
  it("is up once the started show runs, and not for a later one", async () => {
    const host = consoleWith(session("idle", 4));
    vi.mocked(api.checkConfig).mockResolvedValue(report(true));
    vi.mocked(api.start).mockResolvedValue({ generation: 5 });

    await launch(host, "shows/good.toml");

    host.session = session("running", 5);
    expect(launchIsUp(host)).toBe(true);
    host.session = session("running", 6);
    expect(launchIsUp(host)).toBe(false);
  });

  it("drops the refusal the last attempt left", async () => {
    const host = consoleWith(session("idle", 4));
    host.launchProblem = { message: "no such display", report: null };
    vi.mocked(api.checkConfig).mockResolvedValue(report(true));
    vi.mocked(api.start).mockResolvedValue({ generation: 5 });

    await launch(host, "shows/good.toml");

    expect(host.launchProblem).toBeNull();
  });
});
