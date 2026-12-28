<script lang="ts">
  import FieldInput from "$lib/components/FieldInput.svelte";
  import { fieldKinds, showValue } from "$lib/introspect";
  import type { Swatch } from "$lib/types";

  interface Props {
    name: string;
    value: unknown;
    /** Left-marked when the file says something other than the default — the
     *  same flag the "only what I've changed" filter runs on. */
    changed?: boolean;
    help?: string;
    /** The declared type, which decides how the value is rendered: a list or
     *  a table gets a block of its own. */
    type?: string;
    choices?: string[];
    /** `FieldDoc.vocabulary` — with `palette`, turns a color field into
     *  swatches. */
    vocabulary?: string;
    palette?: Swatch[];
    /** Datalist options for a `vocabulary === "media"` field — the media the
     *  scene's own type browses (`mediaPickerLogic.pickerOptions`). */
    options?: string[];
    /** Whether `options` stopped short of every match on the host. */
    truncated?: boolean;
    /** The field's current text, on every keystroke — media fields only. The
     *  form debounces it into a live search. */
    onsearch?: (q: string) => void;
    /** True for a field that takes effect without a restart. Only such a field
     *  is badged. */
    live?: boolean;
    /** A widget instead of a printed value. Off for the rows nothing can edit:
     *  an overlay's parameters, and every row of a read-only console. */
    editable?: boolean;
    /** Why this row prints rather than edits, when the reason is about the
     *  field and not about the token. Unset rows just print. */
    locked?: string;
    /** What the field falls back to when the file stops naming it, which is
     *  what `Clear` will leave behind. */
    baseline?: unknown;
    /** Set while this row carries an edit that hasn't been saved. */
    dirty?: boolean;
    /** Why what is typed isn't a value yet. Blocks the save. */
    error?: string;
    /** The widgets stay but take no input. */
    disabled?: boolean;
    onedit?: (value: unknown, error: string) => void;
    /** Put the field back to `baseline` — how a form removes a key, as opposed
     *  to writing the same text into it. */
    onclear?: () => void;
    /** Drop the unsaved edit and show what is on disk again. */
    onrevert?: () => void;
    /** Drop `error`, leaving any staged edit alone. */
    onunrefuse?: () => void;
    /** A file was picked (or dropped) for this field — present only for a
     *  `vocabulary === "media"` field. The row hands the `File` up rather than
     *  uploading it. */
    onupload?: (file: File) => void;
  }

  let {
    name,
    value,
    changed = false,
    help = "",
    type = "",
    choices = [],
    vocabulary = "",
    palette = [],
    options = [],
    truncated = false,
    onsearch,
    live = false,
    editable = false,
    locked = "",
    baseline = undefined,
    dirty = false,
    error = "",
    disabled = false,
    onedit,
    onclear,
    onrevert,
    onunrefuse,
    onupload,
  }: Props = $props();

  let fileInput = $state<HTMLInputElement | undefined>();

  function fileChosen(event: Event): void {
    const input = event.currentTarget as HTMLInputElement;
    const file = input.files?.[0];
    // Cleared so picking the same name again still fires a change event.
    input.value = "";
    if (file) onupload?.(file);
  }

  let open = $state(false);
  const kinds = $derived(fieldKinds(type));
  // Whether *this* value needs a block of its own, not whether the type could
  // ever produce one: `force_palette_colors` is `int | list`, and the int
  // belongs on the line beside its name.
  const complex = $derived(typeof value === "object" && value !== null);
  const clearable = $derived(changed || dirty);

  const chip = `min-h-9 rounded-md border border-[var(--edge)] px-2 text-xs
                text-[var(--ink-dim)] hover:text-[var(--ink)] disabled:opacity-40`;
</script>

<div
  class="border-l-2 py-1.5 pl-3
         {dirty ? 'border-c64-yellow' : changed ? 'border-[var(--accent)]' : 'border-transparent'}"
>
  <div class="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
    <span class="font-mono text-sm">{name}</span>
    {#if live}
      <span
        class="rounded-full border border-c64-green/50 px-1.5 text-[0.65rem] tracking-wide
               text-c64-green uppercase"
        title="Takes effect without restarting the session"
      >
        live
      </span>
    {/if}
    {#if dirty}
      <span class="text-[0.65rem] tracking-wide text-c64-yellow uppercase">edited</span>
    {/if}
    {#if locked}
      <span
        class="rounded-full border border-[var(--edge)] px-1.5 text-[0.65rem] tracking-wide
               text-[var(--ink-dim)] uppercase"
        title={locked}
      >
        text only
      </span>
    {/if}
    {#if !editable && !complex}
      <span class="font-mono text-sm text-[var(--ink-dim)]">=</span>
      <span class={["font-mono text-sm break-all", !changed && "text-[var(--ink-dim)]"]}>
        {showValue(value)}
      </span>
    {/if}
  </div>

  {#if editable}
    <div class="mt-1 flex flex-wrap items-start gap-2">
      <div class="min-w-40 flex-1">
        <FieldInput
          label={name}
          {kinds}
          {choices}
          {vocabulary}
          {palette}
          {options}
          {truncated}
          {onsearch}
          {value}
          {error}
          {disabled}
          onedit={(v, e) => onedit?.(v, e)}
          {onunrefuse}
        />
      </div>
      {#if onupload}
        <input
          bind:this={fileInput}
          type="file"
          class="hidden"
          onchange={fileChosen}
          aria-label="Choose a file to upload for {name}"
        />
        <button
          class={chip}
          {disabled}
          onclick={() => fileInput?.click()}
          title="Upload a file from this device"
        >
          Upload…
        </button>
      {/if}
      {#if dirty}
        <button
          class={chip}
          {disabled}
          onclick={() => onrevert?.()}
          title="Drop this unsaved edit"
        >
          Undo
        </button>
      {/if}
      {#if clearable}
        <button
          class={chip}
          {disabled}
          onclick={() => onclear?.()}
          title="Stop setting this here — {showValue(baseline)} applies"
        >
          Clear
        </button>
      {/if}
    </div>
    {#if error}
      <p class="mt-1 text-xs text-c64-red">{error}</p>
    {/if}
  {:else if complex}
    <pre
      class="mt-1 max-h-48 overflow-auto rounded-md bg-[var(--panel-alt)] p-2
             font-mono text-xs whitespace-pre">{JSON.stringify(value, null, 1)}</pre>
  {/if}

  {#if help || choices.length || type}
    <button
      onclick={() => (open = !open)}
      aria-expanded={open}
      class="mt-0.5 block w-full text-left text-xs text-[var(--ink-dim)] hover:text-[var(--ink)]"
    >
      <span class={open ? "" : "line-clamp-1"}>{help || type}</span>
    </button>
  {/if}

  {#if open}
    <dl class="mt-1 grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 text-xs text-[var(--ink-dim)]">
      <dt>type</dt>
      <dd class="font-mono">{type || "—"}</dd>
      {#if choices.length}
        <dt>choices</dt>
        <dd class="font-mono break-all">{choices.join(" · ")}</dd>
      {/if}
      {#if baseline !== undefined}
        <dt>unset</dt>
        <dd class="font-mono break-all">{showValue(baseline)}</dd>
      {/if}
    </dl>
  {/if}
</div>
