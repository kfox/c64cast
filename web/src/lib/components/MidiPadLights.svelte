<script lang="ts">
  import type { MidiFeedback, MidiPadLight } from "$lib/types";

  interface Props {
    fields: MidiPadLight[];
    outputs: string[];
    feedback: MidiFeedback;
    /** Given only what changed: the host refuses a value it does not know, and
     *  a profile edited by hand may hold one. */
    onchange: (changed: MidiFeedback) => void;
  }

  let { fields, outputs, feedback, onchange }: Props = $props();

  const port = $derived(String(feedback.port ?? ""));
  const control =
    "min-h-11 w-full min-w-0 rounded-lg border border-[var(--edge)] bg-[var(--surface)] px-3";

  function setNumber(field: MidiPadLight, text: string): void {
    const value = text === "" ? field.default : Math.trunc(Number(text));
    onchange({ [field.name]: Math.min(Math.max(value, 0), field.hi) });
  }
</script>

<details class="rounded-lg border border-[var(--edge)] px-3 py-2 text-sm">
  <summary class="min-h-9 cursor-pointer content-center font-medium">Pad lights</summary>
  <div class="space-y-3 py-2">
    <p class="text-[var(--ink-dim)]">
      A controller that lights its pads by note, such as a Launchpad, can show clips and effects.
      Each number is the color your controller gives that velocity. The lights work when
      midi_feedback is on under performance.
    </p>
    <label class="block">
      <span class="mb-1 block text-[var(--ink-dim)]">MIDI output</span>
      <select
        class={control}
        value={port}
        onchange={(e) => onchange({ port: e.currentTarget.value })}
      >
        <option value="">The one named like the controller</option>
        {#if port !== "" && !outputs.includes(port)}
          <option value={port}>{port} (not connected)</option>
        {/if}
        {#each outputs as output (output)}<option value={output}>{output}</option>{/each}
      </select>
    </label>
    <div class="grid gap-3 sm:grid-cols-2">
      {#each fields as field (field.name)}
        <label class="block min-w-0">
          <span class="mb-1 block text-[var(--ink-dim)]">{field.help}</span>
          <input
            class={control}
            type="number"
            min="0"
            max={field.hi}
            step="1"
            value={Number(feedback[field.name] ?? field.default)}
            onchange={(e) => setNumber(field, e.currentTarget.value)}
          />
        </label>
      {/each}
    </div>
  </div>
</details>
