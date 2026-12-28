<script lang="ts">
  import { onDestroy } from "svelte";

  import { api } from "$lib/api";
  import Button from "$lib/components/Button.svelte";
  import Diagnostics from "$lib/components/Diagnostics.svelte";
  import FieldRow from "$lib/components/FieldRow.svelte";
  import LayerBlame from "$lib/components/LayerBlame.svelte";
  import MediaWarnings from "$lib/components/MediaWarnings.svelte";
  import UploadProgress from "$lib/components/UploadProgress.svelte";
  import { configWrites, savedMessage } from "$lib/configWrites.svelte";
  import { debounce } from "$lib/debounce";
  import { searchMedia, type DocIndex } from "$lib/introspect";
  import { kindsForScene, pickerOptions, urlFromDrop } from "$lib/mediaPickerLogic";
  import type {
    ConfigEdit,
    ConfigForm,
    ConfigWritten,
    FormField,
    FormScene,
    FormSection,
    MediaIndex,
    SceneTypeDoc,
  } from "$lib/types";

  interface Props {
    form: ConfigForm;
    docs: DocIndex;
    /** The config ref this form belongs to — what the save PATCHes. */
    path: string;
    readOnly: boolean;
    /** Edits typed but not saved, held by the screen. Keyed by row. */
    pending: Record<string, ConfigEdit>;
    onpending: (next: Record<string, ConfigEdit>) => void;
    /** The text editor holds unsaved edits to this file, which any write from
     *  here drops. */
    sourceEdited: boolean;
    /** Media kind -> what's browsable there (`Config.svelte` fetches one
     *  listing per kind any loaded scene type uses). An absent kind renders an
     *  empty datalist, which is a plain text box. */
    media?: Record<string, MediaIndex>;
  }

  let {
    form,
    docs,
    path,
    readOnly,
    pending,
    onpending,
    sourceEdited,
    media = {},
  }: Props = $props();

  /** What a scene's `file =` field offers from one media kind: its live
   *  search, or the whole listing. A search narrows the list only while the
   *  text it was for is an unsaved edit, so a save, a revert or an upload
   *  brings the listing back. */
  function listing(sceneIndex: number, kind: string, edit?: ConfigEdit): MediaIndex | undefined {
    const found = edit && !edit.reset ? searchResults[searchKey(sceneIndex, kind)] : null;
    return found ?? media[kind];
  }

  /** The datalist options a scene type's `file =` field offers: the union of
   *  every media kind it browses, deduplicated. */
  function mediaOptions(doc: SceneTypeDoc | undefined, sceneIndex: number, edit?: ConfigEdit): string[] {
    const entries = kindsForScene(doc).flatMap(
      (kind) => listing(sceneIndex, kind, edit)?.entries ?? [],
    );
    return [...new Set(pickerOptions(entries))];
  }

  /** Whether any kind this scene type browses has stopped short of every
   *  match on the host — a live search past `MAX_FILES`, or the unfiltered
   *  listing itself. */
  function mediaTruncated(doc: SceneTypeDoc | undefined, sceneIndex: number, edit?: ConfigEdit): boolean {
    return kindsForScene(doc).some((kind) => listing(sceneIndex, kind, edit)?.truncated === true);
  }

  const SEARCH_DEBOUNCE_MS = 250;

  // A live search's result per scene index + kind. Keyed by scene index as
  // well as kind, so searching in one scene never changes the datalist of
  // another that shares its type. `null` means no query is live for that
  // scene+kind, so `listing` falls back to the unfiltered `media` prop.
  let searchResults = $state<Record<string, MediaIndex | null>>({});

  function searchKey(sceneIndex: number, kind: string): string {
    return `${sceneIndex}:${kind}`;
  }

  // One debounced fetch per scene+kind, so a burst within one field coalesces
  // without a keystroke in a *different* field clobbering it.
  // `searchGenerations` pairs with it: each keystroke bumps its key's
  // generation, and an answer to a superseded one is dropped.
  const searchDebouncers = new Map<string, ReturnType<typeof debounce<[string, number]>>>();
  const searchGenerations = new Map<string, number>();

  onDestroy(() => {
    for (const debounced of searchDebouncers.values()) debounced.cancel();
  });

  function debouncedSearch(key: string, kind: string): (q: string, generation: number) => void {
    let debounced = searchDebouncers.get(key);
    if (!debounced) {
      debounced = debounce((q: string, generation: number) => {
        searchMedia(kind, q)
          .then((idx) => {
            if (searchGenerations.get(key) !== generation) return;
            searchResults = { ...searchResults, [key]: idx };
          })
          .catch(() => {
            // Leave whatever was showing rather than blank the datalist.
          });
      }, SEARCH_DEBOUNCE_MS);
      searchDebouncers.set(key, debounced);
    }
    return debounced;
  }

  /** Search every kind scene `sceneIndex` browses — a `file =` field's
   *  datalist is their union, so its search is too. An empty query clears
   *  immediately rather than waiting out the debounce. */
  function searchScene(doc: SceneTypeDoc | undefined, sceneIndex: number, q: string): void {
    for (const kind of kindsForScene(doc)) {
      const key = searchKey(sceneIndex, kind);
      const generation = (searchGenerations.get(key) ?? 0) + 1;
      searchGenerations.set(key, generation);
      if (!q.trim()) forgetSearch(key);
      else debouncedSearch(key, kind)(q, generation);
    }
  }

  function forgetSearch(key: string): void {
    searchResults = { ...searchResults, [key]: null };
  }

  /** Stage what was typed into a media field. A first keystroke starts from
   *  the whole listing: a finished edit's matches are still held, and the
   *  scene at this index may since have become another one. */
  function stageMedia(
    doc: SceneTypeDoc | undefined,
    sceneIndex: number,
    ...staged: Parameters<typeof stage>
  ): void {
    const edit = pending[staged[0]];
    if (!edit || edit.reset) {
      for (const kind of kindsForScene(doc)) forgetSearch(searchKey(sceneIndex, kind));
    }
    stage(...staged);
  }

  /** Hide every field still sitting at its baseline. On by default: a config
   *  has far more settable fields than a show file names. */
  let onlyChanged = $state(true);
  let query = $state("");
  let dropProblem = $state("");

  const write = $derived(configWrites.of(path));
  const busy = $derived(write.busy);
  const problem = $derived(dropProblem || write.problem);

  // Half-typed values, kept here rather than beside the edits: a number that
  // isn't one yet is not carried to another file and back.
  let invalid = $state<Record<string, string>>({});

  const edits = $derived(Object.values(pending));
  const blocked = $derived(Object.values(invalid).some(Boolean));

  /** The sections among the staged edits that a reload will not pick up.
   *
   * A reload re-reads the file and hands the playlist fresh scenes, so a scene
   * edit lands; the connection, the audio threads and the control surfaces are
   * built once with the session and do not. Which sections are which is the
   * host's answer (`SectionDoc.reload`), not a list kept here. */
  const restartEdits = $derived(
    edits.filter((edit) => !!edit.section && !docs.section(edit.section)?.reload),
  );
  const restart = $derived([...new Set(restartEdits.map((edit) => edit.section as string))]);

  /** A row's identity — one string, naming a section *or* a scene index the
   *  way the wire shape does. */
  const sectionKey = (section: string, field: string) => `s:${section}.${field}`;
  const sceneKey = (index: number, field: string) => `n:${index}.${field}`;

  const needle = $derived(query.trim().toLowerCase());

  /** Whether *any* field is named like the query. Names are searched first and
   *  alone — matching help text on "color" pulls in everything that mentions
   *  color — and a query that names nothing falls through to the descriptions,
   *  which the form says it has done. */
  const byName = $derived(
    needle !== "" &&
      [
        ...form.sections.flatMap((s) => s.fields.map((f) => f.name)),
        ...form.scenes.flatMap((s) => s.fields.map((f) => f.name)),
      ].some((name) => name.toLowerCase().includes(needle)),
  );

  function shown(fields: FormField[], key: (f: FormField) => string, help: HelpOf): FormField[] {
    return fields.filter((f) => {
      // An unsaved edit, or text blocking the save, is never hidden by a filter.
      if (pending[key(f)] || invalid[key(f)]) return true;
      // A search outranks the "only what this file changes" filter.
      if (needle) return matches(f.name) || (!byName && help(f.name).toLowerCase().includes(needle));
      return !onlyChanged || !f.is_default;
    });
  }

  type HelpOf = (field: string) => string;

  function matches(name: string): boolean {
    return name.toLowerCase().includes(needle);
  }

  const sections = $derived(
    form.sections
      .map((s: FormSection) => ({
        section: s,
        fields: shown(
          s.fields,
          (f) => sectionKey(s.name, f.name),
          (name) => docs.field(s.name, name)?.help ?? "",
        ),
      }))
      .filter((row) => row.fields.length > 0),
  );

  // Scenes always show: one with every field at its default is still a scene
  // the playlist will run.
  const scenes = $derived(
    form.scenes.map((sc: FormScene, i: number) => ({
      scene: sc,
      index: i,
      fields: shown(
        sc.fields,
        (f) => sceneKey(i, f.name),
        (name) => docs.sceneField(sc.type, name)?.help ?? "",
      ),
    })),
  );

  function overlayEntries(overlay: unknown): [string, unknown][] {
    if (!overlay || typeof overlay !== "object") return [];
    return Object.entries(overlay as Record<string, unknown>).filter(([k]) => k !== "type");
  }

  function overlayType(overlay: unknown): string {
    const type = (overlay as { type?: unknown } | null)?.type;
    return typeof type === "string" ? type : "overlay";
  }

  /** What the row shows: the edit if there is one, else what is on disk. A
   *  cleared row shows what it will fall back to. */
  function shownValue(field: FormField, key: string): unknown {
    const edit = pending[key];
    if (!edit) return field.value;
    return edit.reset ? field.baseline : edit.value;
  }

  function stage(key: string, edit: ConfigEdit, field: FormField, value: unknown, error: string): void {
    invalid = { ...invalid, [key]: error };
    if (error) return;
    // Typing the stored value back is not an edit. JSON-compared, since a list
    // or a table is a value here like any other.
    const same = JSON.stringify(value) === JSON.stringify(field.value);
    onpending(same ? without(key) : { ...pending, [key]: { ...edit, value } });
  }

  /** Stop setting the field here. On a row the file never set, that is the
   *  same as dropping the edit. */
  function clear(key: string, edit: ConfigEdit, field: FormField): void {
    unrefuse(key);
    onpending(field.is_default ? without(key) : { ...pending, [key]: { ...edit, reset: true } });
  }

  function unrefuse(key: string): void {
    invalid = { ...invalid, [key]: "" };
  }

  function revert(key: string): void {
    unrefuse(key);
    onpending(without(key));
  }

  function without(key: string): Record<string, ConfigEdit> {
    const next = { ...pending };
    delete next[key];
    return next;
  }

  function discard(): void {
    invalid = {};
    dropProblem = "";
    configWrites.dismiss(path);
    onpending({});
  }

  /** What it takes to *see* the change that was just saved. */
  function applies(count: number, held: number, sections: string[]): string {
    const named = sections.map((s) => `[${s}]`).join(", ");
    const verb = sections.length === 1 ? "needs" : "need";
    if (held === 0) return count === 1 ? "It applies on a reload." : "They apply on a reload.";
    if (held === count) return `${named} ${verb} the session restarted.`;
    return `${named} ${verb} the session restarted; the rest apply on a reload.`;
  }

  /** Which scene type a new blank scene gets; the options are the host's
   *  list. */
  let newType = $state("video");

  const chip = `min-h-9 rounded-md border border-[var(--edge)] px-2 text-xs
                text-[var(--ink-dim)] hover:text-[var(--ink)] disabled:opacity-40`;

  /** Adding or removing a scene renumbers the ones after it, and every staged
   *  edit and refused text is keyed by index — so the two cannot be in flight at once. Refusing
   *  is better than renumbering the staged edits, which would silently move an
   *  unsaved change onto a different scene. */
  const structuralBlocked = $derived(edits.length > 0 || blocked || sourceEdited);

  function whyBlocked(staged: string): string {
    return sourceEdited
      ? "Save or revert the Source edits first — a change to the scenes would drop those"
      : `Save or discard the staged edits first — ${staged}`;
  }

  /** The ↑/↓ chips for a scene at `index`, built from one shape so the
   *  earlier/later pair cannot drift apart. */
  function moveDirections(index: number, sceneCount: number) {
    return [
      { delta: -1, symbol: "↑", label: "Move this scene earlier", atEdge: index === 0 },
      { delta: 1, symbol: "↓", label: "Move this scene later", atEdge: index === sceneCount - 1 },
    ];
  }

  async function structural(act: () => Promise<ConfigWritten>): Promise<void> {
    dropProblem = "";
    await configWrites.run(path, async () => {
      const written = await act();
      return { written, saved: savedMessage(written) };
    });
  }

  /** Upload a file dropped or picked for a scene's `fieldName`, which then
   *  names where the upload landed. */
  async function uploadFile(index: number, fieldName: string, file: File): Promise<void> {
    if (readOnly || busy || structuralBlocked) return;
    dropProblem = "";
    const kinds = kindsForScene(docs.sceneType(form.scenes[index]?.type ?? ""));
    await configWrites.upload(path, { scene: index, field: fieldName, kinds }, file);
  }

  let dragOverIndex = $state<number | null>(null);

  /** Dropping a **file** onto a scene uploads it (see `uploadFile`); dropping
   *  a **URL** instead sets its `file =` field directly, with no upload
   *  involved. Files are checked first — a Finder or Explorer drag carries
   *  both a `File` and a `file:///` `text/uri-list` entry, and the latter is
   *  not a URL this console should fetch. */
  async function dropUrl(index: number, event: DragEvent): Promise<void> {
    event.preventDefault();
    dragOverIndex = null;
    if (readOnly || busy || structuralBlocked) return;
    const dt = event.dataTransfer;
    const file = dt?.files?.[0];
    if (file) {
      await uploadFile(index, "file", file);
      return;
    }
    const url = urlFromDrop({
      "text/uri-list": dt?.getData("text/uri-list") ?? "",
      "text/plain": dt?.getData("text/plain") ?? "",
    });
    if (!url) {
      dropProblem = "Drop a file or a URL to set a scene's file.";
      return;
    }
    await structural(() => api.patchConfig(path, [{ scene: index, field: "file", value: url }]));
  }

  async function save(): Promise<void> {
    // Read before the save, which clears the staged edits these are derived
    // from when it lands.
    const needsRestart = restart;
    const count = edits.length;
    const held = restartEdits.length;
    dropProblem = "";
    const landed = await configWrites.run(path, async () => {
      const written = await api.patchConfig(path, edits);
      const what = count === 1 ? "1 change" : `${count} changes`;
      const kept = written.backup ? ` The previous version is in ${written.backup}.` : "";
      const saved = `Saved ${what}. ${applies(count, held, needsRestart)}${kept}`;
      return { written, saved, restart: needsRestart };
    });
    if (landed) invalid = {};
  }
</script>

<div class="space-y-6">
  <div class="flex flex-wrap items-center justify-between gap-3">
    <input
      type="search"
      bind:value={query}
      placeholder="Find a setting…"
      aria-label="Find a setting"
      class="min-h-11 min-w-48 flex-1 rounded-lg border border-[var(--edge)] bg-[var(--panel-alt)]
             px-3 text-sm focus-visible:outline-2 focus-visible:outline-[var(--accent)]"
    />
    <label class={["flex items-center gap-2 text-sm", query && "opacity-40"]}>
      <input type="checkbox" bind:checked={onlyChanged} disabled={!!query} class="size-4" />
      Only what this file changes
    </label>
  </div>
  <p class="-mt-4 text-xs text-[var(--ink-dim)]">
    {#if needle && !byName}
      Nothing is <em>named</em> like that, so these are the settings whose description mentions it.
    {:else}
      Values are what the loader resolved, so machine settings and defaults show through. Saving
      writes only what this file changes; <span class="font-mono">Clear</span> takes a setting back
      out of it.
    {/if}
  </p>

  <section>
    <h3 class="mb-2 text-sm font-semibold tracking-wide uppercase">Scenes</h3>
    {#if scenes.length === 0}
      <p class="text-sm text-[var(--ink-dim)]">
        This configuration declares no scenes, so a run of it would have nothing to play.
      </p>
    {/if}
    <div class="space-y-4">
      {#each scenes as row (row.index)}
        {const doc = $derived(docs.sceneType(row.scene.type))}
        <article
          class="rounded-lg border p-3
                 {dragOverIndex === row.index ? 'border-[var(--accent)]' : 'border-[var(--edge)]'}"
          ondragover={(e) => {
            e.preventDefault();
            if (e.dataTransfer) e.dataTransfer.dropEffect = "copy";
            dragOverIndex = row.index;
          }}
          ondragleave={() => (dragOverIndex = null)}
          ondrop={(e) => void dropUrl(row.index, e)}
        >
          <header class="mb-2 flex flex-wrap items-start justify-between gap-2">
            <div class="min-w-0 flex-1">
              <h4 class="text-sm font-medium">
                <span class="text-[var(--ink-dim)]">{row.index + 1}.</span>
                <span class="font-mono">{row.scene.type}</span>
                {#if row.scene.name}
                  <span class="text-[var(--ink-dim)]">— {row.scene.name}</span>
                {/if}
              </h4>
              {#if doc?.help}
                <p class="mt-0.5 text-xs text-[var(--ink-dim)]">{doc.help}</p>
              {/if}
              {#if write.upload?.scene === row.index}
                <div class="mt-1 flex">
                  <UploadProgress upload={write.upload} />
                </div>
              {/if}
            </div>
            {#if !readOnly}
              <div class="flex gap-1">
                {#each moveDirections(row.index, scenes.length) as move (move.delta)}
                  <button
                    class={chip}
                    aria-label={move.label}
                    disabled={busy || structuralBlocked || move.atEdge}
                    title={structuralBlocked
                      ? whyBlocked("reordering renumbers the rest")
                      : move.label}
                    onclick={() =>
                      void structural(() => api.moveScene(path, row.index, row.index + move.delta))}
                  >
                    {move.symbol}
                  </button>
                {/each}
                <button
                  class={chip}
                  disabled={busy || structuralBlocked}
                  title={structuralBlocked
                    ? whyBlocked("adding a scene renumbers the rest")
                    : "Add a copy of this scene straight after it"}
                  onclick={() =>
                    void structural(() => api.addScene(path, { copy: row.index, after: row.index }))}
                >
                  Duplicate
                </button>
                <button
                  class={chip}
                  disabled={busy || structuralBlocked || scenes.length < 2}
                  title={scenes.length < 2
                    ? "A show needs a scene to play"
                    : "Remove this scene from the file"}
                  onclick={() => void structural(() => api.removeScene(path, row.index))}
                >
                  Remove
                </button>
              </div>
            {/if}
          </header>

          {#each row.fields as field (field.name)}
            {const fd = $derived(docs.sceneField(row.scene.type, field.name))}
            {const key = $derived(sceneKey(row.index, field.name))}
            {const edit = $derived({ scene: row.index, field: field.name })}
            <FieldRow
              name={field.name}
              value={shownValue(field, key)}
              baseline={field.baseline}
              changed={!field.is_default}
              dirty={!!pending[key]}
              error={invalid[key] ?? ""}
              disabled={busy}
              editable={!readOnly && field.name !== "type"}
              locked={field.name === "type"
                ? "A scene's type decides what its other fields mean, so changing it rewrites the block — edit this file as source."
                : ""}
              help={fd?.help ?? ""}
              type={fd?.type ?? ""}
              choices={fd?.choices ?? []}
              vocabulary={fd?.vocabulary ?? ""}
              palette={docs.palette}
              options={fd?.vocabulary === "media" ? mediaOptions(doc, row.index, pending[key]) : []}
              truncated={fd?.vocabulary === "media" && mediaTruncated(doc, row.index, pending[key])}
              onsearch={fd?.vocabulary === "media"
                ? (q) => searchScene(doc, row.index, q)
                : undefined}
              live={fd?.apply === "live"}
              onedit={(v, e) =>
                fd?.vocabulary === "media"
                  ? stageMedia(doc, row.index, key, edit, field, v, e)
                  : stage(key, edit, field, v, e)}
              onclear={() => clear(key, edit, field)}
              onrevert={() => revert(key)}
              onunrefuse={() => unrefuse(key)}
              onupload={fd?.vocabulary === "media"
                ? (file) => void uploadFile(row.index, field.name, file)
                : undefined}
            />
          {/each}

          {#each row.scene.overlays as overlay, j (j)}
            {const kind = $derived(overlayType(overlay))}
            {const od = $derived(docs.overlay(kind))}
            <!-- Shown whole rather than filtered, and never edited here: an
                 overlay list is replaced wholesale or not at all, which is the
                 text editor's job. -->
            <div class="mt-3 rounded-md bg-[var(--panel-alt)] p-2">
              <p class="font-mono text-xs">overlay: {kind}</p>
              {#if od?.help}
                <p class="mt-0.5 mb-1 text-xs text-[var(--ink-dim)]">{od.help}</p>
              {/if}
              {#each overlayEntries(overlay) as [key, value] (key)}
                {const pd = $derived(docs.overlayParam(kind, key))}
                <FieldRow name={key} {value} help={pd?.help ?? ""} type={pd?.type ?? ""} />
              {/each}
            </div>
          {/each}
        </article>
      {/each}
    </div>

    {#if !readOnly}
      <div class="mt-3 flex flex-wrap items-center gap-2">
        <label class="sr-only" for="new-scene-type">Type of scene to add</label>
        <select
          id="new-scene-type"
          bind:value={newType}
          disabled={busy || structuralBlocked}
          class="min-h-11 rounded-lg border border-[var(--edge)] bg-[var(--panel-alt)] px-2 py-1
                 font-mono text-sm disabled:opacity-40
                 focus-visible:outline-2 focus-visible:outline-[var(--accent)]"
        >
          {#each docs.sceneTypes as st (st.name)}
            <option value={st.name}>{st.name}</option>
          {/each}
        </select>
        <Button
          disabled={busy || structuralBlocked}
          onclick={() => void structural(() => api.addScene(path, { type: newType }))}
        >
          Add scene
        </Button>
        {#if structuralBlocked}
          <span class="text-xs text-c64-yellow">
            {whyBlocked("adding a scene renumbers the rest")}.
          </span>
        {/if}
      </div>
    {/if}
  </section>

  <section>
    <h3 class="mb-2 text-sm font-semibold tracking-wide uppercase">Settings</h3>
    {#if sections.length === 0}
      <p class="text-sm text-[var(--ink-dim)]">
        {#if query}
          No setting is named like that.
        {:else}
          Every setting is at its default — this configuration is its scenes and nothing else.
        {/if}
      </p>
    {/if}
    <div class="space-y-4">
      {#each sections as row (row.section.name)}
        {const doc = $derived(docs.section(row.section.name))}
        <article>
          <h4 class="font-mono text-sm font-medium">[{row.section.name}]</h4>
          {#if doc?.help}
            <p class="mt-0.5 mb-1 text-xs text-[var(--ink-dim)]">{doc.help}</p>
          {/if}
          {#each row.fields as field (field.name)}
            {const fd = $derived(docs.field(row.section.name, field.name))}
            {const key = $derived(sectionKey(row.section.name, field.name))}
            {const edit = $derived({ section: row.section.name, field: field.name })}
            <FieldRow
              name={field.name}
              value={shownValue(field, key)}
              baseline={field.baseline}
              changed={!field.is_default}
              dirty={!!pending[key]}
              error={invalid[key] ?? ""}
              disabled={busy}
              editable={!readOnly}
              help={fd?.help ?? ""}
              type={fd?.type ?? ""}
              choices={fd?.choices ?? []}
              vocabulary={fd?.vocabulary ?? ""}
              palette={docs.palette}
              live={fd?.apply === "live"}
              onedit={(v, e) => stage(key, edit, field, v, e)}
              onclear={() => clear(key, edit, field)}
              onrevert={() => revert(key)}
              onunrefuse={() => unrefuse(key)}
            />
          {/each}
        </article>
      {/each}
    </div>
  </section>

  {#if readOnly}
    <p class="text-sm text-[var(--ink-dim)]">
      This console holds a read-only token, so the settings are shown but cannot be written.
    </p>
  {:else}
    <div
      class="sticky bottom-[var(--drawer-height)] -mx-5 mt-2 flex flex-wrap items-center gap-2
             border-t border-[var(--edge)] bg-[var(--panel)] px-5 py-3"
    >
      <Button variant="primary" disabled={busy || blocked || sourceEdited || edits.length === 0} onclick={save}>
        {edits.length === 1 ? "Save 1 change" : `Save ${edits.length} changes`}
      </Button>
      <Button disabled={busy || (edits.length === 0 && !blocked)} onclick={discard}>Discard</Button>
      {#if write.upload}
        <span class="text-xs text-c64-yellow">Settings are locked until the upload finishes.</span>
      {:else if sourceEdited}
        <span class="text-xs text-c64-yellow">
          {edits.length ? "Discard these changes or revert" : "Save or revert"} the Source edits first —
          a save here would drop those.
        </span>
      {:else if blocked}
        <span class="text-xs text-c64-red">Something typed isn't a value yet.</span>
      {:else if restart.length}
        <span class="text-xs text-c64-yellow">
          unsaved · {restart.map((s) => `[${s}]`).join(", ")} will need a restart
        </span>
      {:else if edits.length}
        <span class="text-xs text-c64-yellow">unsaved changes</span>
      {/if}
    </div>
  {/if}

  {#if write.saved}
    <div class="rounded-lg border border-c64-green/50 px-3 py-2 text-sm text-c64-green">
      <p>{write.saved}</p>
      <MediaWarnings warnings={write.warnings} heading="It is saved, but:" />
    </div>
  {/if}

  {#if problem}
    <p class="rounded-lg border border-c64-red/50 px-3 py-2 text-sm text-c64-red">{problem}</p>
  {/if}

  {#if write.report}
    <div class="rounded-lg border border-c64-red/50 px-3 py-2 text-sm text-c64-red">
      <p>{write.report.error ?? "This configuration would not load."}</p>
      {#if write.report.messages.length}
        <ul class="mt-1 list-disc pl-5 font-mono text-xs">
          {#each write.report.messages as message, i (i)}
            <li>{message}</li>
          {/each}
        </ul>
      {/if}
      <Diagnostics diagnostics={write.report.diagnostics} />
      <LayerBlame layers={write.report.layers} />
      <p class="mt-1 text-xs text-[var(--ink-dim)]">
        The file is untouched and the changes are still staged.
      </p>
    </div>
  {/if}
</div>
