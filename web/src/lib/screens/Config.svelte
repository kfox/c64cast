<script lang="ts">
  import { onMount, untrack } from "svelte";

  import { api } from "$lib/api";
  import { fetchLibrary, launch, withToggledFavorite } from "$lib/actions";
  import Button from "$lib/components/Button.svelte";
  import ConfigForm from "$lib/components/ConfigForm.svelte";
  import ConfigList from "$lib/components/ConfigList.svelte";
  import TomlEditor from "$lib/components/TomlEditor.svelte";
  import { refDisplayLabel } from "$lib/configListLogic";
  import { configWrites } from "$lib/configWrites.svelte";
  import type { Console } from "$lib/console.svelte";
  import { drafts } from "$lib/drafts.svelte";
  import { describeError } from "$lib/errorsLogic";
  import { DocIndex, documentation, mediaOfKind } from "$lib/introspect";
  import type { Router } from "$lib/router.svelte";
  import type { ConfigDetail, ConfigEdit, ConfigIndex, LibraryState, MediaIndex } from "$lib/types";

  interface Props {
    host: Console;
    router: Router;
    /** Told when the file on screen is deleted, so the shell's shared
     *  selection (the tab-bar Start button) doesn't keep pointing at it. */
    onselect: (ref: string) => void;
  }

  let { host, router, onselect }: Props = $props();

  let index = $state<ConfigIndex | null>(null);
  let library = $state<LibraryState | null>(null);
  let docs = $state<DocIndex | null>(null);
  let detail = $state<ConfigDetail | null>(null);
  let media = $state<Record<string, MediaIndex>>({});
  let loading = $state(false);
  let problem = $state("");
  let view = $state<"form" | "text">("form");

  // Edits survive clicking away to another file — and, because the store is
  // the app's rather than this screen's, away to another *screen* and back.
  let draft = $state("");

  // A click through a long list starts several loads; only the newest is let
  // land, or the screen settles on whichever the network answered last.
  let generation = 0;

  const selected = $derived(router.tail);
  // Trails `selected` while a newly picked file loads, and it is the one being
  // typed into until then.
  const onScreen = $derived(detail?.path ?? "");
  const pending = $derived(drafts.fields(onScreen));
  // A file that does not load has no form to discard them in.
  const settingsEdited = $derived(!!detail?.form && Object.keys(pending).length > 0);
  const edited = $derived(drafts.refs);
  const dirty = $derived(
    (detail !== null && draft !== detail.text) || Object.keys(pending).length > 0,
  );

  /** True when the file on screen is the one the session is running — what
   *  makes "saved" and "in effect" two different things. */
  const isRunning = $derived(
    detail !== null &&
      host.session?.state === "running" &&
      host.session.config_path === detail.abs_path,
  );

  onMount(() => {
    void refreshIndex();
    void refreshLibrary();
    documentation()
      .then((d) => (docs = d))
      .catch((e: unknown) => (problem = describeError(e)));
    return configWrites.listen({ onlanded: reread, onuploaded: refreshMedia });
  });

  $effect(() => (onScreen ? configWrites.show(onScreen) : undefined));

  // `untrack` so this reacts to the *ref* only: `load` reads the draft map,
  // which changes on every keystroke, and would refetch the file being typed
  // into.
  $effect(() => {
    const ref = selected;
    untrack(() => void load(ref));
  });

  // Whichever media kinds the loaded config's scenes browse — `mediaOfKind`
  // caches per kind, not per config.
  $effect(() => {
    const form = detail?.form;
    const loadedDocs = docs;
    if (!form || !loadedDocs) return;
    const kinds = new Set(
      form.scenes.flatMap((sc) => loadedDocs.sceneType(sc.type)?.media_kinds ?? []),
    );
    untrack(() => {
      for (const kind of kinds) {
        if (kind in media) continue;
        mediaOfKind(kind)
          .then((idx) => (media = { ...media, [kind]: idx }))
          .catch((e: unknown) => (problem = describeError(e)));
      }
    });
  });

  async function refreshIndex(): Promise<void> {
    try {
      index = await api.configs();
    } catch (e) {
      problem = describeError(e);
    }
  }

  async function refreshLibrary(): Promise<void> {
    try {
      library = await fetchLibrary();
    } catch (e) {
      problem = describeError(e);
    }
  }

  async function toggleFavorite(ref: string, on: boolean): Promise<void> {
    try {
      library = await withToggledFavorite(library, ref, on);
    } catch (e) {
      problem = describeError(e);
    }
  }

  async function createNew(): Promise<void> {
    const root = index?.roots.find((r) => !r.readonly);
    const path = window.prompt(
      "Path for the new configuration (inside a writable root):",
      root ? `${root.label}/new.toml` : "new.toml",
    );
    if (!path) return;
    try {
      await api.createConfig(path);
      await refreshIndex();
      router.go("config", path);
    } catch (e) {
      problem = describeError(e);
    }
  }

  async function duplicate(): Promise<void> {
    if (!selected) return;
    const suggested = selected.replace(/(\.toml)?$/i, "-copy.toml");
    const path = window.prompt("Path for the duplicate:", suggested);
    if (!path) return;
    try {
      await api.createConfig(path, selected);
      await refreshIndex();
      router.go("config", path);
    } catch (e) {
      problem = describeError(e);
    }
  }

  async function remove(): Promise<void> {
    if (!selected) return;
    if (!window.confirm(`Delete ${selected}? This cannot be undone.`)) return;
    try {
      await api.deleteConfig(selected);
      drafts.clear(selected);
      await refreshIndex();
      router.go("config");
      onselect("");
    } catch (e) {
      problem = describeError(e);
    }
  }

  async function load(ref: string): Promise<void> {
    const token = ++generation;
    if (!ref) {
      detail = null;
      draft = "";
      return;
    }
    loading = true;
    problem = "";
    try {
      const loaded = await api.config(ref);
      if (token !== generation) return;
      detail = loaded;
      draft = drafts.text(ref) ?? loaded.text;
      // By `ref`: once this screen is left, `onScreen` is frozen on the config before.
      if (draft === loaded.text) drafts.setText(ref, null);
    } catch (e) {
      if (token !== generation) return;
      detail = null;
      problem = describeError(e);
    } finally {
      if (token === generation) loading = false;
    }
  }

  function edit(text: string): void {
    draft = text;
    drafts.setText(onScreen, text === (detail?.text ?? "") ? null : text);
  }

  function stage(next: Record<string, ConfigEdit>): void {
    drafts.setFields(onScreen, next);
  }

  /** A write changes what the file *is*, so the form is re-read. */
  async function reread(ref: string, held: string[]): Promise<void> {
    const before = detail;
    if (ref === selected) {
      heldBack = [...new Set([...heldBack, ...held])];
      await load(ref);
    }
    // Another load has taken over, and what is showing predates the write.
    if (ref === onScreen && detail === before) detail = null;
    void refreshIndex();
  }

  /** Sections saved on this screen that a reload will not pick up: a fact
   *  about one file and one run of the session. */
  let heldBack = $state<string[]>([]);
  const run = $derived(host.session?.generation);

  $effect(() => {
    selected;
    run;
    untrack(() => (heldBack = []));
  });

  /** Rebuild the running scenes from the file just saved. Only offered for
   *  the config that is actually running — a reload is the supervisor's, not
   *  this file's. */
  async function reload(): Promise<void> {
    problem = "";
    try {
      await api.reload();
    } catch (e) {
      problem = describeError(e);
    }
  }

  /** Stop and start the session on this config — what a reload cannot do: the
   *  connection, the audio threads and the control surfaces are built once,
   *  and the settings that configure them are read exactly then. */
  async function restart(): Promise<void> {
    problem = "";
    try {
      await api.switch(selected);
      heldBack = [];
    } catch (e) {
      problem = describeError(e);
    }
  }

  /** `media` is replaced rather than mutated, which is what rebuilds
   *  ConfigForm's own cache (keyed off this same object). */
  async function refreshMedia(kinds: string[]): Promise<void> {
    for (const kind of kinds) {
      try {
        media = { ...media, [kind]: await mediaOfKind(kind) };
      } catch (e) {
        problem = describeError(e);
      }
    }
  }

  const clock = (t: number) => new Date(t * 1000).toLocaleString();

  let launching = $state(false);

  async function start(ref: string): Promise<void> {
    launching = true;
    problem = "";
    try {
      await launch(host, ref);
    } catch (e) {
      problem = describeError(e);
    } finally {
      launching = false;
    }
  }
</script>

<div class="grid gap-4 lg:grid-cols-[minmax(0,20rem)_minmax(0,1fr)]">
  <section class="panel min-w-0 p-5">
    <header class="mb-3 flex items-center justify-between gap-3">
      <h2 class="text-lg font-semibold">Editor</h2>
      <Button onclick={refreshIndex}>Refresh</Button>
    </header>
    {#if !host.readOnly}
      <div class="mb-3 flex flex-wrap gap-2">
        <Button onclick={createNew}>New</Button>
        <Button disabled={!selected} onclick={duplicate}>Duplicate</Button>
        <Button variant="danger" disabled={!selected} onclick={remove}>Delete</Button>
      </div>
    {/if}
    {#if index === null}
      <p class="text-sm text-[var(--ink-dim)]">Loading…</p>
    {:else}
      <ConfigList
        {index}
        {edited}
        tall
        value={selected}
        onselect={(ref: string) => router.go("config", ref)}
        onstart={(ref: string) => {
          router.go("config", ref);
          void start(ref);
        }}
        favorites={library?.favorites ?? []}
        onfavorite={toggleFavorite}
      />
    {/if}
  </section>

  <section class="panel min-w-0 p-5">
    {#if problem}
      <p class="mb-4 rounded-lg border border-c64-red/50 px-3 py-2 text-sm text-c64-red">
        {problem}
      </p>
    {/if}

    {#if !selected}
      <h2 class="text-lg font-semibold">No configuration selected</h2>
      <p class="mt-2 text-sm text-[var(--ink-dim)]">
        Pick a file to read what it sets and what it leaves alone, edit it, and save it back. The
        Session screen is where one gets started.
      </p>
    {:else if loading && detail === null}
      <p class="text-sm text-[var(--ink-dim)]">Loading {refDisplayLabel(selected)}…</p>
    {:else if detail}
      <header class="mb-4 flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 class="font-mono text-lg font-semibold break-all">{refDisplayLabel(detail.path)}</h2>
          <p class="mt-1 text-xs text-[var(--ink-dim)]">
            {detail.size} bytes · {clock(detail.mtime)}
            {#if detail.kind === "ensemble"}
              · ensemble master over {detail.systems.join(", ")}
            {/if}
          </p>
        </div>
        {#if !host.readOnly && !isRunning}
          <Button
            variant="primary"
            disabled={launching || host.busy}
            onclick={() => start(onScreen)}
          >
            {host.session?.state === "running" ? "Switch to this" : "Start"}
          </Button>
        {/if}
      </header>

      {#if isRunning}
        <div class="mb-4 space-y-2 rounded-lg bg-[var(--panel-alt)] px-3 py-2">
          <div class="flex flex-wrap items-center gap-3">
            <p class="flex-1 text-sm">
              This is what the session is running. A save lands on disk; the show picks it up on a
              reload.
            </p>
            {#if !host.readOnly}
              <Button onclick={reload}>Reload scenes</Button>
            {/if}
          </div>
          {#if heldBack.length}
            <div class="flex flex-wrap items-center gap-3 border-t border-[var(--edge)] pt-2">
              <p class="flex-1 text-sm text-c64-yellow">
                A reload will not pick up {heldBack.map((s) => `[${s}]`).join(", ")} — those are
                read once, when the session starts.
              </p>
              {#if !host.readOnly}
                <Button variant="primary" onclick={restart}>Restart on this config</Button>
              {/if}
            </div>
          {/if}
        </div>
      {/if}

      {#if detail.error}
        <p class="mb-4 rounded-lg border border-c64-red/50 px-3 py-2 text-sm text-c64-red">
          This file does not load: {detail.error}
        </p>
      {/if}

      {#if detail.unknown_keys.length}
        <ul class="mb-4 rounded-lg border border-c64-yellow/50 px-3 py-2 text-sm text-c64-yellow">
          {#each detail.unknown_keys as key, i (i)}
            <li>
              <span class="font-mono">[{key.section}] {key.key}</span>
              {key.hint ? `— ${key.hint}` : "is not a key c64cast knows."}
            </li>
          {/each}
        </ul>
      {/if}

      <div class="mb-4 flex flex-wrap items-center gap-2">
        <div class="flex gap-1 rounded-lg border border-[var(--edge)] p-1" role="tablist">
          {#each [["form", "Settings"], ["text", "Source"]] as [id, label] (id)}
            <button
              role="tab"
              aria-selected={view === id}
              onclick={() => (view = id as "form" | "text")}
              class="min-h-9 rounded-md px-3 text-sm
                     {view === id ? 'bg-[var(--accent)] text-[var(--accent-ink)]' : ''}"
            >
              {label}
            </button>
          {/each}
        </div>
        {#if dirty}
          <span class="text-xs text-c64-yellow">edited, not saved</span>
        {/if}
      </div>

      {#if view === "text"}
        {#key detail.path}
          <TomlEditor
            path={detail.path}
            value={draft}
            baseline={detail.text}
            readOnly={host.readOnly}
            {settingsEdited}
            onchange={edit}
          />
        {/key}
      {:else if detail.form && docs}
        {#key detail.path}
          <ConfigForm
            form={detail.form}
            {docs}
            path={detail.path}
            readOnly={host.readOnly}
            {pending}
            sourceEdited={drafts.text(onScreen) !== undefined}
            {media}
            onpending={stage}
          />
        {/key}
      {:else if detail.kind === "ensemble"}
        <p class="text-sm text-[var(--ink-dim)]">
          An ensemble master is authored across several files, so there is no single set of settings
          to lay out. Edit it as source.
        </p>
      {:else if detail.error}
        <p class="text-sm text-[var(--ink-dim)]">
          Settings cannot be shown for a file that does not load. Fix it as source.
        </p>
      {:else}
        <p class="text-sm text-[var(--ink-dim)]">Loading the field documentation…</p>
      {/if}
    {/if}
  </section>
</div>
