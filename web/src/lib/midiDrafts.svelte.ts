import type { MidiFeedback, MidiMapping } from "./types";

interface MidiDraft {
  mappings: MidiMapping[];
  /** The pad lights that differ from the saved ones, null while none do. */
  feedback: MidiFeedback | null;
}

/** Unsaved mappings by controller, held for the whole app for the reason
 *  `Drafts` is: the MIDI screen is unmounted by a look at Live. */
class MidiDrafts {
  /** The controller on screen, by port name. */
  port = $state("");
  #byPort = $state<Record<string, MidiDraft>>({});

  of(port: string): MidiDraft | undefined {
    return this.#byPort[port];
  }

  set(port: string, draft: MidiDraft): void {
    this.#byPort = { ...this.#byPort, [port]: draft };
  }

  clear(port: string): void {
    const { [port]: _dropped, ...rest } = this.#byPort;
    this.#byPort = rest;
  }

  get count(): number {
    return Object.keys(this.#byPort).length;
  }
}

export const midiDrafts = new MidiDrafts();
