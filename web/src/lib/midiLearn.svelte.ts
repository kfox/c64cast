import { api, ApiError } from "./api";
import type { MidiHeard, MidiLearnState } from "./types";

const POLL_MS = 200;

/** One learn session on the host, kept alive by polling it: the host gives it
 *  up a few seconds after the polls stop. */
export class MidiLearn {
  listening = $state(false);
  heard = $state<MidiHeard | null>(null);
  problem = $state("");

  #id: string | null = null;
  /** Counts starts and stops, so an answer to a request made before the last
   *  one is known to be stale. */
  #turn = 0;
  #timer: ReturnType<typeof setTimeout> | null = null;
  #fingerOff = false;
  #forget = false;
  #polling = false;

  /** Returns whether the host is now listening. `borrow` takes the port from a
   *  running show. */
  async start(port: string, borrow: boolean): Promise<boolean> {
    this.stop();
    const turn = this.#turn;
    this.problem = "";
    this.listening = true;
    try {
      const state = await api.midiLearnStart(port, borrow);
      if (turn !== this.#turn) {
        void api.midiLearnStop(state.id).catch(() => {});
        return false;
      }
      this.#id = state.id;
      this.#absorb(state);
    } catch (e) {
      if (turn === this.#turn) this.#fail(e);
    }
    return this.listening;
  }

  stop(): void {
    const id = this.#id;
    this.#end();
    if (id !== null) void api.midiLearnStop(id).catch(() => {});
  }

  /** The user says the button is up, which only they can know. */
  fingerOff(): void {
    this.#fingerOff = true;
    void this.#poll();
  }

  /** Drop what was heard and wait for the next control. */
  forget(): void {
    this.heard = null;
    if (!this.listening) return;
    this.#forget = true;
    void this.#poll();
  }

  #end(): void {
    this.#turn++;
    this.#id = null;
    if (this.#timer !== null) clearTimeout(this.#timer);
    this.#timer = null;
    this.#fingerOff = this.#forget = this.#polling = false;
    this.listening = false;
    this.heard = null;
  }

  #fail(e: unknown): void {
    this.#end();
    this.problem = e instanceof ApiError ? e.message : "The host did not answer.";
  }

  #absorb(state: MidiLearnState): void {
    if (state.ended !== null) {
      this.#end();
      this.problem = state.ended;
      return;
    }
    // A poll that heard nothing new must not look like another touch.
    if (!this.#forget && JSON.stringify(state.heard) !== JSON.stringify(this.heard)) {
      this.heard = state.heard;
    }
    this.#timer = setTimeout(() => void this.#poll(), POLL_MS);
  }

  async #poll(): Promise<void> {
    if (this.#polling || this.#id === null) return;
    if (this.#timer !== null) clearTimeout(this.#timer);
    this.#polling = true;
    const turn = this.#turn;
    const said = { finger_off: this.#fingerOff, forget: this.#forget };
    this.#fingerOff = this.#forget = false;
    try {
      const state = await api.midiLearnPoll(this.#id, said);
      if (turn !== this.#turn) return;
      this.#polling = false;
      this.#absorb(state);
    } catch (e) {
      if (turn === this.#turn) this.#fail(e);
    }
  }
}
