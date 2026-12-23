// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type {
  ConfigDetail,
  ConfigEdit,
  ConfigWritten,
  Introspection,
  MediaUploaded,
  Warning,
} from "$lib/types";

const A = "shows/a.toml";
const B = "shows/b.toml";
const CLIP: MediaUploaded = {
  spec: "videos/clip.mp4",
  name: "clip.mp4",
  kind: "video",
  bytes: 4,
  renamed: false,
};

interface Deferred<T> {
  promise: Promise<T>;
  resolve: (value: T) => void;
  reject: (reason: unknown) => void;
}

function deferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

const field = (name: string, type: string, vocabulary = "") => ({
  name,
  type,
  default: null,
  required: false,
  help: "",
  choices: [],
  applies_to: [],
  apply: "rebuild" as const,
  vocabulary,
});

const INTROSPECTION: Introspection = {
  sections: [{ name: "video", help: "", reload: false, fields: [field("device", "str")] }],
  scene_types: [
    {
      name: "video",
      help: "",
      displays: [],
      fields: [field("file", "str", "media")],
      media_kinds: ["video"],
    },
    {
      name: "generative",
      help: "",
      displays: [],
      fields: [field("file", "str", "media")],
      media_kinds: ["sid", "audio"],
    },
  ],
  overlays: [],
  live_targets: [],
  midi_actions: [],
  midi_types: [],
  palette: [],
};

interface StoredConfig {
  file: string;
  device: string;
}

type UploadOptions = {
  onProgress?: (loaded: number, total: number, computable: boolean) => void;
  signal?: AbortSignal;
};

/** The daemon as the console sees it: two configs on disk, and an upload that
 *  finishes when the test says so. */
class FakeHost {
  disk: Record<string, StoredConfig> = {
    [A]: { file: "a.mp4", device: "cam-a" },
    [B]: { file: "b.mp4", device: "cam-b" },
  };
  sceneType: Record<string, string> = { [A]: "video", [B]: "video" };
  mediaSpecs = ["videos/old.mp4"];
  music: Record<string, string[]> = { sid: ["sids/old.sid"], audio: ["audio/old.mp3"] };
  /** Held before an unsearched listing answers, per media kind. */
  listingGate: Record<string, Promise<unknown>> = {};
  /** What a search answers, by query, and what it waits for first. */
  searches: Record<string, string[]> = {};
  searchGate: Record<string, Promise<unknown>> = {};
  upload = deferred<MediaUploaded>();
  progress: NonNullable<UploadOptions["onProgress"]> = () => {};
  patches: [string, ConfigEdit[]][] = [];
  /** Held before answering, per ref, for a request the test keeps in flight. */
  readGate: Record<string, Promise<unknown>> = {};
  writeGate: Promise<unknown> = Promise.resolve();
  warnings: Warning[] = [];

  detail(ref: string): ConfigDetail {
    const { file, device } = this.disk[ref];
    const row = (name: string, value: string) => ({ name, value, baseline: "", is_default: false });
    return {
      path: ref,
      abs_path: `/host/${ref}`,
      text: `device = "${device}"\nfile = "${file}"\n`,
      size: 1,
      mtime: 1,
      kind: "config",
      systems: [],
      unknown_keys: [],
      error: null,
      form: {
        sections: [{ name: "video", fields: [row("device", device)] }],
        scenes: [{ type: this.sceneType[ref], name: "", fields: [row("file", file)], overlays: [] }],
      },
    };
  }

  written(ref: string): ConfigWritten {
    return {
      ok: true,
      path: ref,
      abs_path: `/host/${ref}`,
      bytes: 1,
      backup: null,
      unknown_keys: [],
      systems: [],
      warnings: this.warnings,
    };
  }

  async patch(ref: string, edits: ConfigEdit[]) {
    this.patches.push([ref, edits]);
    await this.writeGate;
    for (const edit of edits) {
      this.disk[ref][edit.field as keyof StoredConfig] = String(edit.value);
    }
    return { ...this.written(ref), edits, text: "" };
  }

  uploadMedia(_name: string, _file: File, { onProgress, signal }: UploadOptions = {}) {
    if (onProgress) this.progress = onProgress;
    signal?.addEventListener("abort", () => this.upload.reject(new Error("upload canceled")));
    return this.upload.promise;
  }
}

let fake: FakeHost;
let socket: { onmessage?: (event: { data: string }) => void };
let unmountApp: () => Promise<void>;
let flushSync: () => void;

async function settled(): Promise<void> {
  for (let i = 0; i < 5; i++) {
    await new Promise((resolve) => setTimeout(resolve, 0));
    flushSync();
  }
}

const screenText = () => document.body.textContent ?? "";

function button(label: string): HTMLButtonElement | undefined {
  return [...document.querySelectorAll("button")].find(
    (b) => b.textContent?.trim().replace(/\s+/g, " ") === label,
  );
}

async function click(label: string): Promise<void> {
  const found = button(label);
  expect(found, `a "${label}" button`).toBeDefined();
  found!.click();
  await settled();
}

async function visit(path: string): Promise<void> {
  window.history.pushState({}, "", path);
  window.dispatchEvent(new Event("popstate"));
  await settled();
}

const open = (ref: string) => visit(`/config/${ref}`);

function control(label: string): HTMLInputElement {
  const found = document.querySelector<HTMLInputElement>(`[aria-label="${label}"]`);
  expect(found, `the ${label} control`).not.toBeNull();
  return found!;
}

/** Type as a person can: not at all into a control that takes no input. */
async function type(label: string, text: string): Promise<void> {
  const box = control(label);
  if (box.disabled || box.readOnly) return;
  box.value = text;
  box.dispatchEvent(new Event("input", { bubbles: true }));
  await settled();
}

const mediaSuggestions = () =>
  [...document.querySelectorAll("datalist option")].map((o) => o.getAttribute("value"));

async function startUpload(): Promise<void> {
  const picker = control("Choose a file to upload for file");
  Object.defineProperty(picker, "files", { value: [new File(["clip"], "clip.mp4")] });
  picker.dispatchEvent(new Event("change", { bubbles: true }));
  await settled();
}

async function finishUpload(): Promise<void> {
  fake.upload.resolve(CLIP);
  await settled();
}

beforeEach(async () => {
  vi.resetModules();
  vi.stubGlobal(
    "WebSocket",
    class {
      onmessage?: (event: { data: string }) => void;
      constructor() {
        socket = this;
      }
      close() {}
    },
  );
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );

  fake = new FakeHost();
  const { api } = await import("$lib/api");
  const files = [A, B].map((path) => ({
    path,
    root: "shows",
    rel: path.slice("shows/".length),
    name: path,
    size: 1,
    mtime: 1,
    readonly: false,
  }));
  const roots = [{ label: "shows", path: "/host/shows", readonly: false }];
  vi.spyOn(api, "update").mockRejectedValue(new Error("offline"));
  vi.spyOn(api, "configs").mockResolvedValue({ roots, files, truncated: false });
  vi.spyOn(api, "library").mockResolvedValue({ favorites: [], recents: [] });
  vi.spyOn(api, "screen").mockRejectedValue(new Error("no screen"));
  vi.spyOn(api, "introspect").mockResolvedValue(INTROSPECTION);
  vi.spyOn(api, "media").mockImplementation(async (kind, q = "") => {
    await (q ? fake.searchGate[q] : fake.listingGate[kind]);
    const listing = fake.music[kind] ?? fake.mediaSpecs;
    const specs = q ? (fake.searches[q] ?? []) : listing;
    return {
      kind,
      roots: [],
      entries: specs.map((spec) => ({ spec, name: spec, is_dir: false, size: 1, mtime: 1 })),
      truncated: false,
    };
  });
  vi.spyOn(api, "config").mockImplementation(async (ref) => {
    await fake.readGate[ref];
    return fake.detail(ref);
  });
  vi.spyOn(api, "patchConfig").mockImplementation((ref, edits) => fake.patch(ref, edits));
  vi.spyOn(api, "saveConfig").mockImplementation(async (ref) => {
    await fake.writeGate;
    return fake.written(ref);
  });
  vi.spyOn(api, "uploadMedia").mockImplementation((name, file, options) =>
    fake.uploadMedia(name, file, options),
  );

  window.history.replaceState({}, "", `/config/${A}`);
  const svelte = await import("svelte");
  const { default: App } = await import("./App.svelte");
  flushSync = svelte.flushSync;
  const app = svelte.mount(App, { target: document.body });
  unmountApp = () => svelte.unmount(app);
  await settled();
});

afterEach(async () => {
  await unmountApp();
  document.body.replaceChildren();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("an upload whose config is not on screen", () => {
  const AWAY: [string, () => Promise<void>][] = [
    ["another config", () => open(B)],
    ["another screen", () => visit("/live")],
    ["the Source view", () => click("Source")],
  ];

  it.each(AWAY)("keeps its progress and Cancel on %s", async (_where, leave) => {
    await startUpload();
    await leave();
    fake.progress(2, 4, true);
    await settled();

    expect(screenText()).toContain("Uploading clip.mp4 — 50% of 4 B");

    await click("Cancel");
    expect(screenText()).toContain("upload canceled");
    expect(fake.patches).toEqual([]);
  });

  it.each(AWAY)("reports a failure on %s", async (_where, leave) => {
    await startUpload();
    await leave();
    fake.upload.reject(new Error("network error"));
    await settled();

    expect(screenText()).toContain("clip.mp4: network error");
  });

  it("reports a refused write of the uploaded name", async () => {
    const { ApiError } = await import("$lib/api");
    const report = { ok: false, error: "scene 1 is broken", messages: [], warnings: [] };
    vi.spyOn(fake, "patch").mockRejectedValue(new ApiError(422, "refused", { detail: report }));
    await startUpload();
    await open(B);
    await finishUpload();

    expect(screenText()).toContain("scene 1 is broken");
  });

  it("drops a failure once dismissed", async () => {
    await startUpload();
    await open(B);
    fake.upload.reject(new Error("network error"));
    await settled();
    await click("Dismiss");

    expect(screenText()).not.toContain("network error");
  });

  it("writes its own config and leaves the other one's edits staged", async () => {
    await startUpload();
    await open(B);
    await type("device", "cam-b2");
    await finishUpload();

    expect(fake.patches).toEqual([[A, [{ scene: 0, field: "file", value: CLIP.spec }]]]);
    expect(control("device").value).toBe("cam-b2");
    expect(button("Save 1 change")?.disabled).toBe(false);
  });
});

describe("returning to a config while it uploads", () => {
  const AWAY: [string, () => Promise<void>][] = [
    ["another config", () => open(B)],
    ["another screen", () => visit("/live")],
  ];

  it.each(AWAY)("shows the upload once, and its result, after %s", async (_where, leave) => {
    await startUpload();
    await leave();
    await open(A);

    expect(document.querySelectorAll("progress")).toHaveLength(1);
    expect(button("Add scene")?.disabled).toBe(true);

    fake.mediaSpecs = [CLIP.spec];
    await finishUpload();

    expect(document.querySelectorAll("progress")).toHaveLength(0);
    expect(screenText()).toContain("Uploaded clip.mp4. Saved.");
    expect(control("file").value).toBe(CLIP.spec);

    await open(B);
    expect(mediaSuggestions()).toEqual([CLIP.spec]);
  });

  it("shows the result of one that finished meanwhile", async () => {
    await startUpload();
    await open(B);
    await finishUpload();
    expect(screenText()).not.toContain("Uploaded clip.mp4.");
    await open(A);

    expect(screenText()).toContain("Uploaded clip.mp4. Saved.");
    expect(control("file").value).toBe(CLIP.spec);

    await open(B);
    await open(A);
    expect(screenText()).not.toContain("Uploaded clip.mp4.");
  });
});

describe("editing a config while it is being written", () => {
  it("discards nothing it let somebody type during an upload", async () => {
    await startUpload();
    await type("device", "cam-a2");
    const shown = control("device").value;
    await finishUpload();

    expect(control("device").value).toBe(shown);
  });

  it("takes no setting during an upload, and takes them again after", async () => {
    await startUpload();
    expect(control("device").disabled).toBe(true);
    expect(screenText()).toContain("Settings are locked until the upload finishes");

    await finishUpload();
    await type("device", "kept");
    expect(control("device").value).toBe("kept");
    expect(button("Save 1 change")?.disabled).toBe(false);
  });

  it("takes settings again after a canceled upload", async () => {
    await startUpload();
    await click("Cancel");

    expect(control("device").disabled).toBe(false);
  });

  it("takes no setting after leaving and returning", async () => {
    await startUpload();
    await open(B);
    expect(control("device").disabled).toBe(false);
    await open(A);

    expect(control("device").disabled).toBe(true);
  });

  it("takes no source text during an upload", async () => {
    await startUpload();
    await click("Source");
    expect(control("Configuration source").readOnly).toBe(true);

    await finishUpload();
    expect(control("Configuration source").readOnly).toBe(false);
    expect(control("Configuration source").value).toContain(CLIP.spec);
  });

  it("takes no setting while a save is in flight", async () => {
    const gate = deferred<void>();
    fake.writeGate = gate.promise;
    await type("device", "cam-a2");
    await click("Save 1 change");
    expect(control("file").disabled).toBe(true);

    gate.resolve();
    await settled();
    expect(screenText()).toContain("Saved 1 change.");
    expect(button("Save 0 changes")).toBeDefined();
    expect(control("file").disabled).toBe(false);
  });

  it("offers no Cancel once the file has landed", async () => {
    const gate = deferred<void>();
    fake.writeGate = gate.promise;
    await startUpload();
    expect(button("Cancel")?.disabled).toBe(false);
    await finishUpload();
    expect(button("Cancel")?.disabled).toBe(true);

    gate.resolve();
    await settled();
  });

  it("shows what a source save warns about", async () => {
    fake.warnings = [{ system: "", scene: 0, field: "file", detail: "x.mp4 is not on this host" }];
    await click("Source");
    await type("Configuration source", "x = 1\n");
    await click("Save");

    expect(screenText()).toContain("x.mp4 is not on this host");
  });

  it("takes no source text while a source save is in flight", async () => {
    const gate = deferred<void>();
    fake.writeGate = gate.promise;
    await click("Source");
    await type("Configuration source", "x = 1\n");
    await click("Save");
    expect(control("Configuration source").readOnly).toBe(true);

    gate.resolve();
    await settled();
    expect(screenText()).toContain("Saved 1 bytes.");
    expect(control("Configuration source").readOnly).toBe(false);
  });
});

describe("a config whose write landed but has not been read back", () => {
  const VIEWS: [string, () => boolean][] = [
    ["Settings", () => control("device").disabled],
    ["Source", () => control("Configuration source").readOnly],
  ];

  it.each(VIEWS)("takes no edit against the old file in %s", async (view, locked) => {
    await startUpload();
    await click(view);
    const reread = deferred<void>();
    fake.readGate[A] = reread.promise;
    await finishUpload();

    expect(fake.disk[A].file).toBe(CLIP.spec);
    expect(locked()).toBe(true);

    reread.resolve();
    await settled();
    expect(locked()).toBe(false);
    expect(screenText()).toContain("Uploaded clip.mp4. Saved.");
  });
});

describe("the offer to restart a running config", () => {
  const OFFER = "A reload will not pick up [video]";

  function running(generation: number): void {
    const session = { state: "running", config_ref: A, config_path: `/host/${A}`, generation };
    socket.onmessage?.({ data: JSON.stringify({ session }) });
  }

  beforeEach(async () => {
    running(1);
    await type("device", "cam-a2");
    await click("Save 1 change");
    expect(screenText()).toContain(OFFER);
  });

  it("outlasts a source save", async () => {
    await click("Source");
    await type("Configuration source", "x = 1\n");
    await click("Save");

    expect(screenText()).toContain("Saved 1 bytes.");
    expect(screenText()).toContain(OFFER);
  });

  it("outlasts an upload", async () => {
    await startUpload();
    await finishUpload();

    expect(screenText()).toContain("Uploaded clip.mp4. Saved.");
    expect(screenText()).toContain(OFFER);
  });

  it("outlasts a reload", async () => {
    const { api } = await import("$lib/api");
    const reload = vi.spyOn(api, "reload").mockResolvedValue(undefined as never);
    await click("Reload scenes");

    expect(reload).toHaveBeenCalled();
    expect(screenText()).toContain(OFFER);
  });

  it.each([
    ["another config", () => open(B)],
    ["another screen", () => visit("/live")],
  ])("outlasts a look at %s", async (_where, leave) => {
    await leave();
    expect(screenText()).not.toContain(OFFER);
    await open(A);

    expect(screenText()).toContain(OFFER);
  });

  it("is made for a save that landed while another config was open", async () => {
    running(2);
    await settled();
    expect(screenText()).not.toContain(OFFER);
    const gate = deferred<void>();
    fake.writeGate = gate.promise;
    await type("device", "cam-a3");
    await click("Save 1 change");
    await open(B);
    gate.resolve();
    await settled();
    await open(A);

    expect(screenText()).toContain(OFFER);
  });

  it("is not made for a save to a config still loading", async () => {
    running(2);
    await open(B);
    const gate = deferred<void>();
    fake.writeGate = gate.promise;
    await type("device", "cam-b2");
    await click("Save 1 change");
    await open(A);
    const reread = deferred<void>();
    fake.readGate[B] = reread.promise;
    await open(B);
    gate.resolve();
    await settled();

    expect(control("device").value).toBe("cam-a2");
    expect(screenText()).not.toContain(OFFER);
    reread.resolve();
    await settled();
  });

  it("restarts the config that is showing while another loads", async () => {
    const { api } = await import("$lib/api");
    const restart = vi.spyOn(api, "switch").mockResolvedValue({ generation: 2 });
    const loaded = deferred<void>();
    fake.readGate[B] = loaded.promise;
    await open(B);
    await click("Restart on this config");

    expect(restart).toHaveBeenCalledWith(A);
    loaded.resolve();
    await settled();
  });

  it("ends for a config that was not open when the session restarted", async () => {
    await visit("/live");
    running(2);
    await settled();
    await open(A);

    expect(screenText()).not.toContain(OFFER);
  });

  it("ends once the session has been restarted from elsewhere", async () => {
    running(1);
    await settled();
    expect(screenText()).toContain(OFFER);
    running(2);
    await settled();

    expect(screenText()).not.toContain(OFFER);
  });
});

describe("typing while another config is still loading", () => {
  let loaded: Deferred<void>;

  beforeEach(() => {
    loaded = deferred<void>();
    fake.readGate[B] = loaded.promise;
  });

  async function finishLoading(): Promise<void> {
    loaded.resolve();
    await settled();
  }

  it("stages a setting for the config that is showing", async () => {
    await open(B);
    await type("device", "cam-a2");
    expect(button("Save 1 change")?.disabled).toBe(false);
    await finishLoading();

    expect(control("device").value).toBe("cam-b");
    await open(A);
    expect(control("device").value).toBe("cam-a2");
  });

  it("stages source text for the config that is showing", async () => {
    await click("Source");
    await open(B);
    await type("Configuration source", "# a, edited\n");
    await finishLoading();

    expect(control("Configuration source").value).toContain("cam-b");
    await open(A);
    expect(control("Configuration source").value).toBe("# a, edited\n");
  });

  it("starts the config that is showing", async () => {
    const { api } = await import("$lib/api");
    const preflight = vi.spyOn(api, "checkConfig").mockRejectedValue(new Error("refused"));
    await open(B);
    await click("Start");

    expect(preflight).toHaveBeenCalledWith(A);
  });

  it("stops showing a config once a write has changed its file", async () => {
    await startUpload();
    await open(B);
    expect(control("device").value).toBe("cam-a");
    await finishUpload();

    expect(document.querySelector('[aria-label="device"]')).toBeNull();
    await finishLoading();
    expect(control("device").value).toBe("cam-b");
  });

  it("keeps the first config's source edits when the screen is left", async () => {
    await click("Source");
    await type("Configuration source", "# a, edited\n");
    await open(B);
    await visit("/live");
    await finishLoading();
    await open(A);
    await click("Source");

    expect(control("Configuration source").value).toBe("# a, edited\n");
  });

  it("takes no edit against the old file after leaving and returning mid-read", async () => {
    await startUpload();
    const reread = deferred<void>();
    fake.readGate[A] = reread.promise;
    await finishUpload();
    await open(B);
    const again = deferred<void>();
    fake.readGate[A] = again.promise;
    await open(A);
    reread.resolve();
    await settled();

    expect(document.querySelector('[aria-label="device"]')).toBeNull();
    again.resolve();
    await settled();
    expect(control("file").value).toBe(CLIP.spec);
  });
});

describe("deleting a config", () => {
  let deleted: Deferred<{ ok: boolean }>;

  beforeEach(async () => {
    const { api } = await import("$lib/api");
    deleted = deferred();
    vi.spyOn(api, "deleteConfig").mockReturnValue(deleted.promise);
    vi.stubGlobal("confirm", () => true);
    await click("Delete");
  });

  async function finishDelete(): Promise<void> {
    deleted.resolve({ ok: true });
    await settled();
  }

  it("closes it and drops it from the Start button", async () => {
    expect(button("Start a")).toBeDefined();
    await finishDelete();

    expect(window.location.pathname).toBe("/config");
    expect(button("Start a")).toBeUndefined();
  });

  it("keeps the edits of one opened before the delete answered", async () => {
    await open(B);
    await type("device", "cam-b2");
    await finishDelete();

    expect(control("device").value).toBe("cam-b2");
    expect(window.location.pathname).toBe(`/config/${B}`);
  });

  it("stays on a screen visited before the delete answered", async () => {
    await visit("/live");
    await finishDelete();

    expect(window.location.pathname).toBe("/live");
    expect(button("Start a")).toBeUndefined();
  });

  it("keeps another config picked before the delete answered", async () => {
    await open(B);
    await visit("/live");
    await finishDelete();

    expect(button("Start b")).toBeDefined();
  });
});

describe("a config edited in both editors", () => {
  async function editSource(): Promise<void> {
    await click("Source");
    await type("Configuration source", "# unsaved\n");
    await click("Settings");
  }

  async function expectSourceKept(): Promise<void> {
    await click("Source");
    expect(control("Configuration source").value).toBe("# unsaved\n");
  }

  it("uploads nothing over unsaved source", async () => {
    await editSource();
    expect(screenText()).toContain("Save or revert the Source edits first");
    await startUpload();
    await finishUpload();

    await expectSourceKept();
    expect(fake.patches).toEqual([]);
  });

  it("saves no settings over unsaved source", async () => {
    await type("device", "cam-a2");
    await editSource();
    await click("Save 1 change");

    expect(screenText()).toContain("Discard these changes or revert the Source edits first");
    await expectSourceKept();
  });

  it("saves no source over unsaved settings", async () => {
    await type("device", "cam-a2");
    await editSource();
    await click("Source");
    await click("Save");

    expect(screenText()).toContain("Revert these edits or discard the Settings ones first");
    await click("Settings");
    expect(control("device").value).toBe("cam-a2");
  });

  it("saves the settings once the source is reverted", async () => {
    await type("device", "cam-a2");
    await editSource();
    await click("Source");
    await click("Revert");
    await click("Settings");
    await click("Save 1 change");

    expect(fake.disk[A].device).toBe("cam-a2");
  });

  it("names the source edits as what keeps a scene from being added", async () => {
    await editSource();

    expect(button("Add scene")?.disabled).toBe(true);
    expect(screenText()).not.toContain("the staged edits first");
  });

  it("saves the settings once the file on disk matches the source draft", async () => {
    await type("device", "cam-a2");
    await click("Source");
    await type("Configuration source", 'device = "cam-x"\nfile = "a.mp4"\n');
    await open(B);
    fake.disk[A].device = "cam-x";
    await open(A);
    await click("Settings");

    expect(button("Save 1 change")?.disabled).toBe(false);
  });

  it("saves the source of a file that no longer loads, whatever was staged", async () => {
    await type("device", "cam-a2");
    await open(B);
    const read = fake.detail.bind(fake);
    vi.spyOn(fake, "detail").mockImplementation((ref) => ({
      ...read(ref),
      error: "broken",
      form: null,
    }));
    await open(A);
    await click("Source");
    await type("Configuration source", "# fixed\n");

    expect(button("Save")?.disabled).toBe(false);
  });
});

describe("the suggestions under a scene's file box", () => {
  const LISTING = ["videos/old.mp4"];
  const MUSIC = ["audio/old.mp3", "sids/old.sid"];

  /** Past ConfigForm's search debounce. */
  async function debounced(): Promise<void> {
    await new Promise((resolve) => setTimeout(resolve, 300));
    await settled();
  }

  async function search(text: string): Promise<void> {
    await type("file", text);
    await debounced();
  }

  async function clearFile(): Promise<void> {
    const clear = [...document.querySelectorAll("button")].find(
      (b) =>
        b.textContent?.trim() === "Clear" &&
        b.compareDocumentPosition(control("file")) & Node.DOCUMENT_POSITION_PRECEDING,
    );
    clear!.click();
    await settled();
  }

  beforeEach(() => {
    fake.searches = { cat: ["videos/cat.mp4"], dog: ["videos/dog.mp4"] };
  });

  it("appear once the host's listing arrives", () => {
    expect(mediaSuggestions()).toEqual(LISTING);
  });

  it("follow each search, and are the whole listing once the box is empty", async () => {
    await search("cat");
    expect(mediaSuggestions()).toEqual(["videos/cat.mp4"]);
    await search("dog");
    expect(mediaSuggestions()).toEqual(["videos/dog.mp4"]);
    await type("file", "");
    expect(mediaSuggestions()).toEqual(LISTING);
  });

  it("ignore a search for text erased before it was sent", async () => {
    await type("file", "cat");
    await type("file", "");
    await debounced();
    expect(mediaSuggestions()).toEqual(LISTING);
  });

  it("ignore an answer to text since typed over", async () => {
    const slow = deferred<void>();
    fake.searchGate.cat = slow.promise;
    await search("cat");
    await type("file", "dog");
    slow.resolve();
    await settled();
    expect(mediaSuggestions()).toEqual(LISTING);
    await debounced();
    expect(mediaSuggestions()).toEqual(["videos/dog.mp4"]);
  });

  it("are the whole listing again once the edit is discarded", async () => {
    await search("cat");
    await click("Discard");
    expect(mediaSuggestions()).toEqual(LISTING);
  });

  it("are the whole listing again once the field is cleared", async () => {
    await search("cat");
    await clearFile();
    expect(control("file").value).toBe("");
    expect(mediaSuggestions()).toEqual(LISTING);
  });

  it("offer a file uploaded after a searched edit was saved", async () => {
    await search("cat");
    await click("Save 1 change");
    fake.mediaSpecs = [CLIP.spec, ...LISTING];
    await startUpload();
    await finishUpload();
    expect(mediaSuggestions()).toEqual(fake.mediaSpecs);
  });

  it("send no search still waiting when the form is left", async () => {
    const { api } = await import("$lib/api");
    await type("file", "dog");
    await visit("/live");
    await debounced();
    expect(api.media).not.toHaveBeenCalledWith("video", "dog");
  });

  it.each(["Discard", "Save 1 change", "Clear"])(
    "forget a search once its edit ends with %s, whatever is typed next",
    async (end) => {
      await search("cat");
      if (end === "Clear") await clearFile();
      else await click(end);
      await type("file", "dog");
      expect(mediaSuggestions()).toEqual(LISTING);
    },
  );

  it("narrow every kind the scene browses, and widen them together", async () => {
    fake.sceneType[B] = "generative";
    await open(B);
    expect(mediaSuggestions()).toEqual(MUSIC);
    await search("cat");
    expect(mediaSuggestions()).toEqual(["videos/cat.mp4"]);
    await click("Discard");
    expect(mediaSuggestions()).toEqual(MUSIC);
  });

  it("keep the kinds that were listed while an uploaded file's kind was listed again", async () => {
    fake.sceneType[B] = "generative";
    const slow = deferred<void>();
    await startUpload();
    fake.listingGate.video = slow.promise;
    await finishUpload();
    await open(B);
    expect(mediaSuggestions()).toEqual(MUSIC);
    slow.resolve();
    await settled();
    expect(mediaSuggestions()).toEqual(MUSIC);
  });
});

describe("the MIDI tab", () => {
  const tab = () =>
    [...document.querySelectorAll("nav button")].find((b) => b.textContent?.includes("MIDI"));

  it("marks unsaved mappings", async () => {
    const { midiDrafts } = await import("$lib/midiDrafts.svelte");
    midiDrafts.set("Grid", { mappings: [], feedback: null });
    await settled();
    expect(tab()?.querySelector("[title]")?.getAttribute("title")).toBe(
      "1 controller with unsaved edits",
    );
  });

  it("is not offered to a read-only login", async () => {
    socket.onmessage?.({ data: JSON.stringify({ role: "viewer" }) });
    await settled();
    expect(tab()).toBeUndefined();
  });
});
