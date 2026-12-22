import { describe, expect, it } from "vitest";

import {
  blankMapping,
  controlName,
  describeMapping,
  joinTarget,
  mappingProblem,
  profileNotices,
  splitTarget,
  withAction,
  withMapping,
  withoutControl,
} from "./midiMapLogic";
import type { ConfigForm, MidiActionDoc, MidiFieldDoc, MidiHeard, MidiTypeDoc } from "./types";

const field = (over: Partial<MidiFieldDoc>): MidiFieldDoc => ({
  name: "slot",
  kind: "int",
  help: "Slot",
  required: true,
  choices: [],
  lo: 1,
  hi: null,
  default: null,
  ...over,
});

const action = (name: string, over: Partial<MidiActionDoc> = {}): MidiActionDoc => ({
  name,
  group: "Show",
  help: name.toUpperCase(),
  types: ["cc", "note", "pc", "mmc"],
  fields: [],
  accepts_latching: true,
  hint: "",
  ...over,
});

const ACTIONS = [
  action("skip"),
  action("jump", { fields: [field({ name: "scene", help: "Scene", lo: 0 })] }),
  action("loop_slot", { fields: [field({})] }),
  action("transport.jog", {
    accepts_latching: false,
    fields: [field({ name: "mode", kind: "choice", required: false, choices: ["rel", "abs"] })],
  }),
  action("mouse_move", {
    types: ["cc"],
    accepts_latching: false,
    fields: [field({ name: "scale", kind: "number", required: false, lo: 0, hi: 16 })],
  }),
];

const TYPES: MidiTypeDoc[] = [
  { name: "cc", help: "", numbers: [], number_names: [] },
  { name: "note", help: "", numbers: [], number_names: [] },
  { name: "mmc", help: "", numbers: [1, 2], number_names: ["Stop", "Play"] },
];

const heard = (over: Partial<MidiHeard> = {}): MidiHeard => ({
  kind: "cc",
  number: 20,
  value: 127,
  shape: "button",
  latching: true,
  ask: null,
  ...over,
});

describe("choosing an action", () => {
  it("keeps what was learned about a button", () => {
    const mapping = withAction(blankMapping(heard()), "skip", ACTIONS, heard());
    expect(mapping).toEqual({ type: "cc", number: 20, action: "skip", latching: true });
  });

  it("drops latching where it is refused, and sets the jog mode from the knob", () => {
    const encoder = heard({ shape: "encoder", latching: null });
    const from = { ...blankMapping(encoder), latching: true };
    expect(withAction(from, "transport.jog", ACTIONS, encoder)).toEqual({
      type: "cc",
      number: 20,
      action: "transport.jog",
      mode: "rel",
    });
    const knob = heard({ shape: "knob", latching: null });
    expect(withAction(from, "transport.jog", ACTIONS, knob).mode).toBe("abs");
  });

  it("drops the last action's fields and keeps ones it does not know", () => {
    const from = { type: "note", number: 1, action: "jump", scene: 3, comment: "mine" };
    expect(withAction(from, "skip", ACTIONS, null)).toEqual({
      type: "note",
      number: 1,
      action: "skip",
      comment: "mine",
    });
  });
});

describe("mappingProblem", () => {
  const problem = (over: object) =>
    mappingProblem({ type: "note", number: 1, action: "skip", ...over }, ACTIONS, TYPES);

  it.each([
    ["nothing", {}],
    ["a scene of 0", { action: "jump", scene: 0 }],
    ["an optional field left out", { type: "cc", action: "mouse_move" }],
  ])("accepts %s", (_what, over) => expect(problem(over)).toBeNull());

  it.each([
    ["no action", { action: "" }],
    ["a missing required field", { action: "jump" }],
    ["a slot of 0", { action: "loop_slot", slot: 0 }],
    ["a fraction", { action: "jump", scene: 1.5 }],
    ["a number past the end", { number: 128 }],
    ["no number", { number: NaN }],
    ["an MMC command there is none of", { type: "mmc", number: 3 }],
    ["a control that cannot do it", { action: "mouse_move" }],
    ["a scale past its limit", { type: "cc", action: "mouse_move", scale: 17 }],
  ])("refuses %s", (_what, over) => expect(problem(over)).not.toBeNull());
});

describe("the list of mappings", () => {
  const skip = { type: "note", number: 1, action: "skip" };
  const jump = { type: "note", number: 2, action: "jump", scene: 0 };

  it("replaces a mapping of the same control in place", () => {
    const next = { ...skip, action: "jump", scene: 4 };
    expect(withMapping([skip, jump], next, null)).toEqual([next, jump]);
  });

  it("moves an edited mapping to another control, over the one that had it", () => {
    const moved = { ...skip, number: 2 };
    expect(withMapping([skip, jump], moved, "note:1")).toEqual([moved]);
  });

  it("removes one control", () => {
    expect(withoutControl([skip, jump], "note:1")).toEqual([jump]);
  });

  it("reads in words", () => {
    expect(describeMapping(jump, ACTIONS)).toBe("JUMP · scene 0");
    expect(describeMapping({ ...skip, latching: true }, ACTIONS)).toBe("SKIP · latching");
    expect(controlName("mmc", 2, TYPES)).toBe("MMC Play");
    expect(controlName("cc", 14, TYPES)).toBe("CC 14");
  });
});

describe("an effect parameter's layer", () => {
  it.each([
    ["effect.decay", "effect.decay", 0],
    ["fx2.decay", "effect.decay", 2],
    ["effect[1].decay", "effect.decay", 1],
    ["mode.border", "mode.border", 0],
  ])("splits %s", (target, base, layer) => {
    expect(splitTarget(target)).toEqual({ base, layer });
  });

  it("joins them again", () => {
    expect(joinTarget("effect.decay", 2)).toBe("fx2.decay");
    expect(joinTarget("effect.decay", 0)).toBe("effect.decay");
    expect(joinTarget("mode.border", 2)).toBe("mode.border");
  });
});

describe("profileNotices", () => {
  const CONTROLLER = { port: "Launchpad X MIDI", profile: "launchpad-x-midi" };
  const form = (over: Record<string, unknown> = {}): ConfigForm => ({
    sections: [
      {
        name: "midi_control",
        fields: Object.entries({
          enabled: true,
          controller_profile: "auto",
          port: null,
          cc_map: [],
          ...over,
        }).map(([name, value]) => ({
          name,
          value,
          baseline: null,
          is_default: !(name in over),
        })),
      },
    ],
    scenes: [],
  });
  const notices = (over?: Record<string, unknown>, inputs = [CONTROLLER.port]) =>
    profileNotices(form(over), CONTROLLER, inputs);

  it("has nothing to say when a show would use the profile", () => {
    expect(notices()).toEqual([]);
    expect(notices({ port: "launchpad" })).toEqual([]);
    expect(notices({ controller_profile: "launchpad-x-midi" })).toEqual([]);
    expect(profileNotices(null, CONTROLLER, [])).toEqual([]);
  });

  it.each([
    ["MIDI control being off", { enabled: false }, "MIDI control is off"],
    ["profiles being off", { controller_profile: "off" }, "ignores saved profiles"],
    ["another profile", { controller_profile: "keys" }, 'named "keys"'],
    ["another port", { port: "Keystep" }, 'named "Keystep"'],
    ["a cc_map of its own", { cc_map: [{}] }, "cc_map of its own"],
  ])("mentions %s", (_what, over, text) => {
    expect(notices(over)).toEqual([expect.stringContaining(text)]);
  });

  it("mentions a default port that is another controller", () => {
    expect(notices({}, ["Keystep", CONTROLLER.port])).toEqual([
      expect.stringContaining('the first one: "Keystep"'),
    ]);
  });

  it("reads the port setting the way the host does", () => {
    expect(notices({ port: "default" })).toEqual([]);
    expect(notices({ port: "launchpad" }, ["Launchpad Mini"])).toEqual([]);
    expect(notices({ port: "launchpad" }, ["Launchpad Mini", CONTROLLER.port])).toEqual([
      expect.stringContaining('which is "Launchpad Mini"'),
    ]);
  });
});
