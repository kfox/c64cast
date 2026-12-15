<script lang="ts">
  import type { Upload } from "$lib/configWrites.svelte";
  import { uploadLabel } from "$lib/uploadLogic";

  interface Props {
    upload: Upload;
  }

  let { upload }: Props = $props();
</script>

<div class="flex min-w-0 flex-1 items-center gap-2">
  <progress
    class="h-1.5 flex-1 accent-[var(--accent)]"
    value={upload.computable ? upload.loaded : undefined}
    max={upload.computable ? upload.total : undefined}
  ></progress>
  <span class="shrink-0 text-xs text-[var(--ink-dim)]">
    {uploadLabel(upload.name, upload.loaded, upload.total, upload.computable)}
  </span>
  <button
    type="button"
    class="min-h-9 shrink-0 rounded-md border border-[var(--edge)] px-2 text-xs
           text-[var(--ink-dim)] hover:text-[var(--ink)] disabled:opacity-40"
    disabled={!upload.abort}
    onclick={() => upload.abort?.abort()}
  >
    Cancel
  </button>
</div>
