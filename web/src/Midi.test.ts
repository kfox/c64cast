// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Console } from "$lib/console.svelte";
import type { Router } from "$lib/router.svelte";
import type {
  Introspection,
  MidiFeedback,
  MidiHeard,
  MidiMapping,
  MidiOverview,
} from "$lib/types";

const PORT = "Launchpad X MIDI";
const SKIP: MidiMapping = { type: "note", number: 36, action: "skip" };

const doc = (name: string, help: string) => ({
  name,
  group: "Show",
  help,
  types: ["cc", "note"],
  fields: [],
  accepts_latching: true,
  hint: "",
});

const INTROSPECTION: Introspection = {
  sections: [],
  scene_types: [],
  overlays: [],
  palette: [],
  live_targets: [],
  midi_actions: [doc("skip", "Skip to the next scene"), doc("pause", "Pause the show")],
  midi_types: [
    { name: "cc", help: "Control change", numbers: [], number_names: [] },
    { name: "note", help: "Note", numbers: [], number_names: [] },
  ],
};

const heardNote = (number: number): MidiHeard => ({
  kind: "note",
  number,
  value: 90,
  shape: null,
  latching: null,
  ask: null,
});

/** The host as this screen sees it. */
class FakeHost {
  held: string | null = null;
  mappings: MidiMapping[] = [SKIP];
  heard: MidiHeard | null = null;
  ended: string | null = null;
  started: [string, boolean][] = [];
  stopped: string[] = [];
  said: { finger_off: boolean; forget: boolean }[] = [];
  saved: [string, MidiMapping[], MidiFeedback | undefined][] = [];

  overview(): MidiOverview {
    return {
      available: true,
      problem: null,
      inputs: [PORT],
      outputs: [],
      controllers: [
        {
          port: PORT,
          profile: "launchpad-x-midi",
          learned_as: "",
          mappings: this.mappings,
          feedback: { active: 9 },
          problem: null,
        },
      ],
      pad_lights: [{ name: "active", help: "The clip that is playing", hi: 127, default: 21 }],
      held_port: this.held,
    };
  }

  state() {
    return { id: "s1", ended: this.ended, heard: this.heard };
  }
}

let fake: FakeHost;
let host: { readOnly: boolean; busy: boolean; session: Record<string, unknown> };
let api: typeof import("$lib/api").api;
let unmountScreen: () => Promise<void>;
let flushSync: () => void;

async function settled(ms = 0): Promise<void> {
  for (let i = 0; i < 5; i++) {
    await vi.advanceTimersByTimeAsync(ms);
    flushSync();
  }
}

const text = () => (document.body.textContent ?? "").replace(/\s+/g, " ");

const button = (label: string) =>
  [...document.querySelectorAll("button")].find(
    (b) => (b.getAttribute("aria-label") ?? b.textContent?.trim().replace(/\s+/g, " ")) === label,
  );

async function click(label: string): Promise<void> {
  const found = button(label);
  expect(found, `a "${label}" button`).toBeDefined();
  found!.click();
  await settled();
}

async function pick(label: string, value: string): Promise<void> {
  const select = [...document.querySelectorAll("label")]
    .find((l) => l.textContent?.trim().startsWith(label))
    ?.querySelector("select");
  expect(select, `the ${label} list`).toBeTruthy();
  select!.value = value;
  select!.dispatchEvent(new Event("change", { bubbles: true }));
  await settled();
}

async function touch(heard: MidiHeard): Promise<void> {
  fake.heard = heard;
  await settled(250);
}

async function open(): Promise<void> {
  const svelte = await import("svelte");
  const { default: Midi } = await import("$lib/screens/Midi.svelte");
  flushSync = svelte.flushSync;
  const screen = svelte.mount(Midi, {
    target: document.body,
    props: {
      host: host as unknown as Console,
      router: { go: vi.fn() } as unknown as Router,
      config: "",
    },
  });
  unmountScreen = () => svelte.unmount(screen);
  await settled();
}

beforeEach(async () => {
  vi.useFakeTimers();
  vi.resetModules();
  fake = new FakeHost();
  host = { readOnly: false, busy: false, session: { state: "idle", generation: 0 } };
  ({ api } = await import("$lib/api"));
  vi.spyOn(api, "introspect").mockResolvedValue(INTROSPECTION);
  vi.spyOn(api, "midi").mockImplementation(async () => fake.overview());
  vi.spyOn(api, "midiLearnStart").mockImplementation(async (port, borrow) => {
    fake.started.push([port, borrow]);
    return fake.state();
  });
  vi.spyOn(api, "midiLearnPoll").mockImplementation(async (_id, said) => {
    fake.said.push(said);
    if (said.forget) fake.heard = null;
    return fake.state();
  });
  vi.spyOn(api, "midiLearnStop").mockImplementation(async (id) => void fake.stopped.push(id));
  vi.spyOn(api, "saveMidiProfile").mockImplementation(async (port, mappings, feedback) => {
    fake.saved.push([port, mappings, feedback]);
    fake.mappings = mappings;
    return { ok: true, profile: "launchpad-x-midi" };
  });
});

afterEach(async () => {
  await unmountScreen();
  document.body.replaceChildren();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe("mapping a control", () => {
  it("learns it, binds it and saves the profile", async () => {
    await open();
    await click("Learn");
    expect(text()).toContain("Listening.");
    await touch(heardNote(40));
    expect(text()).toContain("Heard Note 40");
    await pick("Action", "pause");
    await click("Add mapping");
    expect(text()).toContain("Not saved yet.");
    expect(fake.said.some((s) => s.forget)).toBe(true);
    await click("Save");

    const added = { type: "note", number: 40, action: "pause" };
    expect(fake.saved).toEqual([[PORT, [SKIP, added], undefined]]);
    expect(text()).toContain("Saved. A show loads its controller mappings when it starts.");
  });

  it("keeps the form on its control once it has an action", async () => {
    await open();
    await click("Learn");
    await touch(heardNote(40));
    await pick("Action", "pause");
    await touch(heardNote(41));
    await click("Map Note 41 instead");
    await pick("Action", "skip");
    await click("Add mapping");
    await click("Save");
    expect(fake.saved[0][1]).toEqual([SKIP, { type: "note", number: 41, action: "skip" }]);
  });

  it("asks whether the finger is off a button that sent one value", async () => {
    await open();
    await click("Learn");
    const cc: MidiHeard = { ...heardNote(20), kind: "cc", shape: "button", ask: "finger_off" };
    await touch(cc);
    await pick("Action", "pause");
    await click("Yes, it is off");
    expect(fake.said.some((s) => s.finger_off)).toBe(true);
    await touch({ ...cc, ask: null, latching: true });
    await click("Add mapping");
    await click("Save");
    expect(fake.saved[0][1][1]).toEqual({ type: "cc", number: 20, action: "pause", latching: true });
  });

  it("edits and removes what is there", async () => {
    await open();
    await click("Edit Note 36");
    await pick("Action", "pause");
    await click("Update mapping");
    await click("Save");
    expect(fake.saved[0][1]).toEqual([{ ...SKIP, action: "pause" }]);
    await click("Remove Note 36");
    await click("Save");
    expect(fake.saved[1][1]).toEqual([]);
  });

  it("moves to the form when a mapping is edited", async () => {
    await open();
    await click("Edit Note 36");
    expect(document.activeElement?.textContent).toBe("Map a control");
  });

  it("holds an unsaved draft while another tab is open", async () => {
    await open();
    await click("Remove Note 36");
    await unmountScreen();
    await open();
    expect(text()).toContain("Not saved yet.");
    await click("Discard changes");
    expect(button("Edit Note 36")).toBeDefined();
  });
});

describe("the learn session", () => {
  it("stops when the screen is left", async () => {
    await open();
    await click("Learn");
    await unmountScreen();
    await open();
    expect(fake.stopped).toEqual(["s1"]);
  });

  it("says why the host ended it", async () => {
    await open();
    await click("Learn");
    fake.ended = "Learning stopped, because a show started or ended.";
    await settled(250);
    expect(text()).toContain("a show started or ended");
    expect(button("Learn")).toBeDefined();
  });

  it("shows the host's own refusal", async () => {
    const { ApiError } = await import("$lib/api");
    vi.spyOn(api, "midiLearnStart").mockRejectedValue(new ApiError(503, "port is busy", null));
    await open();
    await click("Learn");
    expect(text()).toContain("port is busy");
  });
});

describe("while a show runs", () => {
  beforeEach(() => {
    host.session = { state: "running", generation: 3, config_ref: "shows/a.toml" };
    fake.held = PORT;
  });

  it("takes the controller from it only after asking", async () => {
    await open();
    await click("Learn");
    expect(fake.started).toEqual([]);
    expect(text()).toContain("The running show is using this controller.");
    await click("Learn anyway");
    expect(fake.started).toEqual([[PORT, true]]);
  });

  it("offers the restart that puts a saved profile to use", async () => {
    vi.spyOn(api, "checkConfig").mockResolvedValue({ ok: true } as never);
    const restarted = vi.spyOn(api, "switch").mockResolvedValue({ generation: 4 });
    await open();
    await click("Remove Note 36");
    await click("Save");
    expect(text()).toContain("until you restart it");
    await click("Restart the show");
    expect(restarted).toHaveBeenCalledWith("shows/a.toml");
  });
});

it("asks the host for nothing with a read-only token", async () => {
  host.readOnly = true;
  await open();
  expect(text()).toContain("read-only token");
  expect(api.midi).not.toHaveBeenCalled();
});
