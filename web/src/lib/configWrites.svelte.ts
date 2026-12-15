import { api, reportOf } from "./api";
import { drafts } from "./drafts.svelte";
import { forgetMedia } from "./introspect";
import { uploadMessage } from "./mediaPickerLogic";
import type { ConfigWritten, ValidationReport, Warning } from "./types";

export interface Upload {
  name: string;
  scene: number;
  loaded: number;
  total: number;
  /** False when the browser cannot measure the total. */
  computable: boolean;
  /** Null once the file has landed and only the config write is left. */
  abort: AbortController | null;
}

/** One config's write: in flight while `busy`, its outcome after. */
export interface ConfigWrite {
  busy: boolean;
  upload: Upload | null;
  saved: string;
  warnings: Warning[];
  problem: string;
  report: ValidationReport | null;
}

/** What a successful write has to say for itself. */
export interface Landed {
  written: ConfigWritten;
  saved: string;
  /** The sections written that a reload will not pick up. */
  restart?: string[];
}

export interface UploadTarget {
  scene: number;
  field: string;
  /** The media kinds whose listings the new file belongs in. */
  kinds: string[];
}

export interface WriteListener {
  /** The config stays `busy` until this settles. */
  onlanded: (ref: string) => Promise<void>;
  onuploaded: (kinds: string[]) => void;
}

const IDLE: ConfigWrite = {
  busy: false,
  upload: null,
  saved: "",
  warnings: [],
  problem: "",
  report: null,
};

/** The sentence a finished structural write shows. */
export function savedMessage(written: ConfigWritten): string {
  return `Saved. ${written.backup ? `The previous version is in ${written.backup}.` : ""}`;
}

/**
 * Config writes in flight and how the last one went, keyed by config ref and
 * held for the whole app the way `drafts` is: an upload outlives the form that
 * started it. A write that lands clears its config's drafts, so an editor
 * takes no edits for a config while it is `busy`.
 */
class ConfigWrites {
  #writes = $state<Record<string, ConfigWrite>>({});
  #heldBack = $state<Record<string, string[]>>({});
  #onScreen = $state("");
  #listeners = new Set<WriteListener>();

  of(ref: string): ConfigWrite {
    return this.#writes[ref] ?? IDLE;
  }

  /** Sections of `ref` saved since the session last started that a reload
   *  will not pick up. */
  heldBack(ref: string): string[] {
    return this.#heldBack[ref] ?? [];
  }

  /** A session that starts reads every section afresh. */
  sessionStarted(): void {
    this.#heldBack = {};
  }

  /** Uploads and refusals belonging to configs that are not on screen. */
  get elsewhere(): { ref: string; write: ConfigWrite }[] {
    return Object.entries(this.#writes)
      .filter(([ref, w]) => ref !== this.#onScreen && (w.upload || w.problem || w.report))
      .map(([ref, write]) => ({ ref, write }));
  }

  /** Name the config whose editor is showing. The returned function takes it
   *  off screen again, along with an outcome that has been seen. */
  show(ref: string): () => void {
    this.#onScreen = ref;
    return () => {
      if (this.#onScreen === ref) this.#onScreen = "";
      this.dismiss(ref);
    };
  }

  dismiss(ref: string): void {
    if (!this.of(ref).busy) delete this.#writes[ref];
  }

  listen(listener: WriteListener): () => void {
    this.#listeners.add(listener);
    return () => this.#listeners.delete(listener);
  }

  /** Run one write of `ref`; true if it landed. */
  async run(
    ref: string,
    act: () => Promise<Landed>,
    upload: Upload | null = null,
  ): Promise<boolean> {
    this.#writes[ref] = { ...IDLE, busy: true, upload };
    try {
      await this.#land(ref, await act());
      return true;
    } catch (e) {
      this.#refuse(ref, e);
      return false;
    }
  }

  /** Upload `file`, then point the target field at where it landed. */
  async upload(ref: string, target: UploadTarget, file: File): Promise<void> {
    const abort = new AbortController();
    const upload: Upload = {
      name: file.name,
      scene: target.scene,
      loaded: 0,
      total: file.size,
      computable: true,
      abort,
    };
    let note = `${file.name}: `;

    const act = async (): Promise<Landed> => {
      try {
        const uploaded = await api.uploadMedia(file.name, file, {
          onProgress: (loaded, total, computable) =>
            this.#progress(ref, { loaded, total, computable }),
          signal: abort.signal,
        });
        note = `${uploadMessage(uploaded)} `;
        this.#progress(ref, { abort: null });
        this.#announceMedia(target.kinds);
        const edit = { scene: target.scene, field: target.field, value: uploaded.spec };
        const written = await api.patchConfig(ref, [edit]);
        return { written, saved: `${note}${savedMessage(written)}` };
      } catch (e) {
        if (reportOf(e)) throw e;
        throw new Error(`${note}${messageOf(e)}`);
      }
    };
    await this.run(ref, act, upload);
  }

  #progress(ref: string, change: Partial<Upload>): void {
    const upload = this.#writes[ref]?.upload;
    if (upload) Object.assign(upload, change);
  }

  #announceMedia(kinds: string[]): void {
    kinds.forEach(forgetMedia);
    for (const listener of this.#listeners) listener.onuploaded(kinds);
  }

  async #land(ref: string, { written, saved, restart = [] }: Landed): Promise<void> {
    drafts.clear(ref);
    this.#heldBack[ref] = [...new Set([...this.heldBack(ref), ...restart])];
    await Promise.all([...this.#listeners].map((listener) => listener.onlanded(ref)));
    this.#writes[ref] = { ...IDLE, saved, warnings: written.warnings ?? [] };
  }

  #refuse(ref: string, e: unknown): void {
    const report = reportOf(e);
    this.#writes[ref] = { ...IDLE, report, problem: report ? "" : messageOf(e) };
  }
}

function messageOf(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

/** One store for the app, like `drafts`. */
export const configWrites = new ConfigWrites();
