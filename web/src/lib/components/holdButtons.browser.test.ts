import { afterEach, describe, expect, it } from "vitest";
import { commands, type Locator } from "vitest/browser";
import { render } from "vitest-browser-svelte";

import type { Clip, TransportState } from "$lib/types";

import ClipGrid from "./ClipGrid.svelte";
import TransportBar from "./TransportBar.svelte";

type Sent = [button: string, pressed: boolean][];

interface Rendered {
  button: Locator;
  sent: Sent;
  setReadOnly: () => Promise<void>;
  unmount: () => Promise<void>;
}

const TRANSPORT: TransportState = {
  position: 5,
  duration: 60,
  frozen: false,
  loop: { state: "none", a: null, b: null },
  loop_slots: [],
};

const GATE: Clip = {
  slot: 3,
  name: "Stab",
  type: "video",
  pad: null,
  pad_type: "note",
  launch: "gate",
  quantize: "off",
  loop: false,
  state: "loaded",
};

async function transportButton(name: RegExp): Promise<Rendered> {
  const sent: Sent = [];
  const props = {
    transport: TRANSPORT,
    onverb: (sentVerb: string, extra?: Record<string, unknown>) =>
      sent.push([sentVerb, extra?.pressed as boolean]),
  };
  const screen = await render(TransportBar, props);
  return {
    button: screen.getByRole("button", { name }),
    sent,
    setReadOnly: () => screen.rerender({ readOnly: true }),
    unmount: () => screen.unmount(),
  };
}

async function gatePad(): Promise<Rendered> {
  const sent: Sent = [];
  const screen = await render(ClipGrid, {
    clips: [GATE],
    onpress: (slot: number, pressed: boolean) => sent.push([`pad ${slot}`, pressed]),
  });
  return {
    button: screen.getByRole("button", { name: /Stab/ }),
    sent,
    setReadOnly: () => screen.rerender({ readOnly: true }),
    unmount: () => screen.unmount(),
  };
}

const HOLD_BUTTONS: [key: string, show: () => Promise<Rendered>][] = [
  ["rw", () => transportButton(/Rewind/)],
  ["ff", () => transportButton(/Fast-forward/)],
  ["pad 3", gatePad],
];

describe.each(HOLD_BUTTONS)("the %s button", (key, show) => {
  const ONE_HOLD: Sent = [
    [key, true],
    [key, false],
  ];

  afterEach(() => commands.mouseUp());

  async function pressed(): Promise<Rendered> {
    const shown = await show();
    await commands.mouseDown(shown.button.selector);
    expect(shown.sent).toEqual([[key, true]]);
    return shown;
  }

  it("lets go when the mouse is released off the button", async () => {
    const { sent } = await pressed();
    await commands.mouseMoveAway();
    expect(sent).toEqual([[key, true]]);
    await commands.mouseUp();
    expect(sent).toEqual(ONE_HOLD);
  });

  // A real release ends in both a pointerup and a lostpointercapture, so only
  // one of them at a time shows whether each is wired.
  it.each(["pointerup", "pointercancel", "lostpointercapture"])("lets go on %s", async (type) => {
    const { button, sent } = await pressed();
    button.element().dispatchEvent(new PointerEvent(type, { bubbles: true }));
    expect(sent).toEqual(ONE_HOLD);
  });

  it("lets go when the console turns read-only", async () => {
    const { sent, setReadOnly } = await pressed();
    await setReadOnly();
    expect(sent).toEqual(ONE_HOLD);
  });

  it("lets go when it leaves the screen", async () => {
    const { sent, unmount } = await pressed();
    await unmount();
    expect(sent).toEqual(ONE_HOLD);
  });
});
