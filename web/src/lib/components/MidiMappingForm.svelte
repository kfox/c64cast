<script lang="ts">
  import Button from "$lib/components/Button.svelte";
  import {
    grouped,
    joinTarget,
    mappingProblem,
    splitTarget,
    takesLatching,
    targetLabel,
    withAction,
    withField,
    withLatching,
  } from "$lib/midiMapLogic";
  import type {
    LiveTarget,
    MidiActionDoc,
    MidiFieldDoc,
    MidiHeard,
    MidiMapping,
    MidiTypeDoc,
  } from "$lib/types";

  interface Props {
    mapping: MidiMapping;
    /** What was heard from this mapping's own control, if it was touched. */
    heard: MidiHeard | null;
    actions: MidiActionDoc[];
    types: MidiTypeDoc[];
    targets: LiveTarget[];
    /** What this control does now, when adding the mapping would replace it. */
    replaces: string | null;
    editing: boolean;
    onchange: (mapping: MidiMapping) => void;
    onsubmit: () => void;
    oncancel: () => void;
  }

  let {
    mapping,
    heard,
    actions,
    types,
    targets,
    replaces,
    editing,
    onchange,
    onsubmit,
    oncancel,
  }: Props = $props();

  const action = $derived(actions.find((a) => a.name === mapping.action));
  const type = $derived(types.find((t) => t.name === mapping.type));
  const problem = $derived(mappingProblem(mapping, actions, types));

  const control =
    "min-h-11 w-full min-w-0 rounded-lg border border-[var(--edge)] bg-[var(--surface)] px-3 " +
    "focus-visible:outline-2 focus-visible:outline-[var(--accent)]";

  function setType(name: string): void {
    const numbers = types.find((t) => t.name === name)?.numbers ?? [];
    const number =
      numbers.length > 0 && !numbers.includes(mapping.number) ? numbers[0] : mapping.number;
    onchange(withLatching({ ...mapping, type: name, number }, action, null));
  }

  function setNumeric(field: MidiFieldDoc, text: string): void {
    onchange(withField(mapping, field.name, text === "" ? undefined : Number(text)));
  }

  function setChoice(field: MidiFieldDoc, text: string): void {
    const value = field.choices.find((c) => String(c) === text);
    onchange(withField(mapping, field.name, value));
  }
</script>

<form
  class="space-y-4"
  onsubmit={(e) => {
    e.preventDefault();
    if (problem === null) onsubmit();
  }}
>
  <div class="grid gap-3 sm:grid-cols-[minmax(0,1fr)_minmax(0,10rem)]">
    <label class="min-w-0 text-sm">
      <span class="mb-1 block text-[var(--ink-dim)]">Control sends</span>
      <select class={control} value={mapping.type} onchange={(e) => setType(e.currentTarget.value)}>
        {#each types as option (option.name)}
          <option value={option.name}>{option.help}</option>
        {/each}
      </select>
    </label>
    <label class="min-w-0 text-sm">
      <span class="mb-1 block text-[var(--ink-dim)]">Number</span>
      {#if type && type.numbers.length > 0}
        <select
          class={control}
          value={String(mapping.number)}
          onchange={(e) => onchange({ ...mapping, number: Number(e.currentTarget.value) })}
        >
          {#each type.numbers as number, i (number)}
            <option value={String(number)}>{type.number_names[i]}</option>
          {/each}
        </select>
      {:else}
        <input
          class={control}
          type="number"
          min="0"
          max="127"
          step="1"
          required
          value={mapping.number}
          oninput={(e) => onchange({ ...mapping, number: e.currentTarget.valueAsNumber })}
        />
      {/if}
    </label>
  </div>

  <label class="block text-sm">
    <span class="mb-1 block text-[var(--ink-dim)]">Action</span>
    <select
      class={control}
      value={mapping.action}
      onchange={(e) => onchange(withAction(mapping, e.currentTarget.value, actions, heard))}
    >
      <option value="" disabled>Choose what it does</option>
      {#each grouped(actions) as [group, members] (group)}
        <optgroup label={group}>
          {#each members as member (member.name)}
            <option value={member.name} disabled={!member.types.includes(mapping.type)}>
              {member.help}
            </option>
          {/each}
        </optgroup>
      {/each}
    </select>
  </label>

  {#each action?.fields ?? [] as field (field.name)}
    {const value = $derived(mapping[field.name])}
    {#if field.kind === "target"}
      {const { base, layer } = $derived(splitTarget(String(value ?? "")))}
      <div class="grid gap-3 sm:grid-cols-[minmax(0,1fr)_minmax(0,10rem)]">
        <label class="min-w-0 text-sm">
          <span class="mb-1 block text-[var(--ink-dim)]">{field.help}</span>
          <select
            class={control}
            value={base}
            onchange={(e) =>
              onchange(withField(mapping, field.name, joinTarget(e.currentTarget.value, layer)))}
          >
            <option value="" disabled>Choose a parameter</option>
            {#if base !== "" && !targets.some((t) => t.target === base)}
              <option value={base}>{base}</option>
            {/if}
            {#each grouped(targets) as [group, members] (group)}
              <optgroup label={group}>
                {#each members as target (target.target)}
                  <option value={target.target}>{targetLabel(target)}</option>
                {/each}
              </optgroup>
            {/each}
          </select>
        </label>
        {#if base.startsWith("effect.")}
          <label class="min-w-0 text-sm">
            <span class="mb-1 block text-[var(--ink-dim)]">Effect layer, from 0</span>
            <input
              class={control}
              type="number"
              min="0"
              step="1"
              value={layer}
              oninput={(e) =>
                onchange(
                  withField(
                    mapping,
                    field.name,
                    joinTarget(base, Math.max(0, Math.trunc(Number(e.currentTarget.value)))),
                  ),
                )}
            />
          </label>
        {/if}
      </div>
    {:else if field.kind === "bool"}
      <label class="flex min-h-11 items-center gap-3 text-sm">
        <input
          type="checkbox"
          class="size-5"
          checked={value === true}
          onchange={(e) => onchange(withField(mapping, field.name, e.currentTarget.checked))}
        />
        {field.help}
      </label>
    {:else}
      <label class="block text-sm">
        <span class="mb-1 block text-[var(--ink-dim)]">{field.help}</span>
        {#if field.kind === "choice"}
          <select
            class={control}
            value={String(value ?? field.default ?? "")}
            onchange={(e) => setChoice(field, e.currentTarget.value)}
          >
            {#if field.default === null}
              <option value="" disabled>Choose one</option>
            {/if}
            {#each field.choices as choice (choice)}
              <option value={String(choice)}>{choice}</option>
            {/each}
          </select>
        {:else}
          <input
            class={control}
            type="number"
            min={field.lo ?? undefined}
            max={field.hi ?? undefined}
            step={field.kind === "int" ? 1 : "any"}
            required={field.required}
            placeholder={field.default === null ? undefined : String(field.default)}
            value={value === undefined ? "" : Number(value)}
            oninput={(e) => setNumeric(field, e.currentTarget.value)}
          />
        {/if}
      </label>
    {/if}
  {/each}

  {#if takesLatching(mapping, action)}
    <label class="flex min-h-11 items-center gap-3 text-sm">
      <input
        type="checkbox"
        class="size-5 shrink-0"
        checked={mapping.latching === true}
        onchange={(e) => onchange(withField(mapping, "latching", e.currentTarget.checked))}
      />
      <span>
        Latching button
        <span class="block text-xs text-[var(--ink-dim)]">
          It sends 127 on one press and 0 on the next, and nothing when you let go.
        </span>
      </span>
    </label>
  {/if}

  {#if action?.hint}
    <p class="text-sm text-[var(--ink-dim)]">{action.hint}</p>
  {/if}
  {#if replaces !== null}
    <p class="text-sm text-c64-yellow">This control is already mapped: {replaces}. This replaces it.</p>
  {/if}

  <div class="flex flex-wrap items-center gap-2">
    <Button variant="primary" type="submit" disabled={problem !== null}>
      {editing ? "Update mapping" : "Add mapping"}
    </Button>
    <Button onclick={oncancel}>Cancel</Button>
    {#if problem !== null}
      <span class="text-sm text-[var(--ink-dim)]">{problem}</span>
    {/if}
  </div>
</form>
