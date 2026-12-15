<script lang="ts">
  import { api } from "$lib/api";
  import Button from "$lib/components/Button.svelte";
  import Diagnostics from "$lib/components/Diagnostics.svelte";
  import LayerBlame from "$lib/components/LayerBlame.svelte";
  import MediaWarnings from "$lib/components/MediaWarnings.svelte";
  import UploadProgress from "$lib/components/UploadProgress.svelte";
  import { configWrites } from "$lib/configWrites.svelte";
  import type { ValidationReport } from "$lib/types";

  interface Props {
    /** The config ref being edited. Also the directory a dry-run validation
     *  happens in, so the check needs it as well as the text. */
    path: string;
    value: string;
    /** What is on disk, so "revert" and "dirty" mean something exact. */
    baseline: string;
    readOnly: boolean;
    /** The form holds unsaved edits to this file, which a save here drops. */
    settingsEdited: boolean;
    onchange: (text: string) => void;
  }

  let { path, value, baseline, readOnly, settingsEdited, onchange }: Props = $props();

  let checked = $state<ValidationReport | null>(null);
  let checkProblem = $state("");
  let checking = $state(false);

  const write = $derived(configWrites.of(path));
  const busy = $derived(checking || write.busy);
  const report = $derived(checked ?? write.report);
  const problem = $derived(checkProblem || write.problem);
  const dirty = $derived(value !== baseline);

  function clear(): void {
    checked = null;
    checkProblem = "";
    configWrites.dismiss(path);
  }

  async function check(): Promise<void> {
    clear();
    checking = true;
    try {
      checked = await api.checkConfig(path, value);
    } catch (e) {
      checkProblem = e instanceof Error ? e.message : String(e);
    } finally {
      checking = false;
    }
  }

  async function save(): Promise<void> {
    clear();
    await configWrites.run(path, async () => {
      const written = await api.saveConfig(path, value);
      const kept = written.backup ? ` The previous version is in ${written.backup}.` : "";
      return { written, saved: `Saved ${written.bytes} bytes.${kept}` };
    });
  }
</script>

<div class="space-y-3">
  {#if write.upload}
    <div class="flex">
      <UploadProgress upload={write.upload} />
    </div>
  {/if}

  <textarea
    {value}
    readonly={readOnly || write.busy}
    spellcheck="false"
    autocapitalize="off"
    oninput={(e) => onchange(e.currentTarget.value)}
    aria-label="Configuration source"
    class="h-96 w-full resize-y rounded-lg border border-[var(--edge)] bg-[var(--panel-alt)]
           p-3 font-mono text-xs leading-relaxed whitespace-pre
           focus-visible:outline-2 focus-visible:outline-[var(--accent)]"
  ></textarea>

  {#if readOnly}
    <p class="text-sm text-[var(--ink-dim)]">
      This console holds a read-only token, so the file is shown but cannot be written.
    </p>
  {:else}
    <div class="flex flex-wrap items-center gap-2">
      <Button variant="primary" disabled={busy || !dirty || settingsEdited} onclick={save}>Save</Button>
      <Button disabled={busy} onclick={check}>Check</Button>
      <Button
        disabled={busy || !dirty}
        onclick={() => {
          clear();
          onchange(baseline);
        }}
      >
        Revert
      </Button>
      {#if write.upload}
        <span class="text-xs text-c64-yellow">The file is locked until the upload finishes.</span>
      {:else if dirty && settingsEdited}
        <span class="text-xs text-c64-yellow">
          Revert these edits or discard the Settings ones first — a save here would drop those.
        </span>
      {:else if dirty}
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

  {#if report}
    <div
      class="rounded-lg border px-3 py-2 text-sm
             {report.ok ? 'border-c64-green/50 text-c64-green' : 'border-c64-red/50 text-c64-red'}"
    >
      <p>{report.ok ? "This configuration loads and validates." : report.error}</p>
      {#if report.messages.length}
        <ul class="mt-1 list-disc pl-5 font-mono text-xs">
          {#each report.messages as message, i (i)}
            <li>{message}</li>
          {/each}
        </ul>
      {/if}
      {#if report.unknown_keys.length}
        <ul class="mt-1 list-disc pl-5 text-xs text-c64-yellow">
          {#each report.unknown_keys as key, i (i)}
            <li>
              <span class="font-mono">[{key.section}] {key.key}</span>
              {key.hint ? `— ${key.hint}` : "is not a key c64cast knows."}
            </li>
          {/each}
        </ul>
      {/if}
      <MediaWarnings warnings={report.warnings} />
      <Diagnostics diagnostics={report.diagnostics} />
      <LayerBlame layers={report.layers} />
    </div>
  {/if}
</div>
