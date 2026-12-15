<script lang="ts">
  import Button from "$lib/components/Button.svelte";
  import UploadProgress from "$lib/components/UploadProgress.svelte";
  import { refDisplayLabel } from "$lib/configListLogic";
  import { configWrites } from "$lib/configWrites.svelte";
</script>

{#each configWrites.elsewhere as { ref, write } (ref)}
  {#if write.upload}
    <div class="flex items-center gap-3 rounded-lg border border-[var(--edge)] px-3 py-2 text-sm">
      <span class="font-mono break-all">{refDisplayLabel(ref)}</span>
      <UploadProgress upload={write.upload} />
    </div>
  {:else}
    <div
      class="flex items-start justify-between gap-3 rounded-lg border border-c64-red/50 px-3 py-2
             text-sm text-c64-red"
      role="alert"
    >
      <p class="min-w-0 break-words">
        <span class="font-mono">{refDisplayLabel(ref)}</span> —
        {write.problem || (write.report?.error ?? "This configuration would not load.")}
      </p>
      <Button onclick={() => configWrites.dismiss(ref)}>Dismiss</Button>
    </div>
  {/if}
{/each}
