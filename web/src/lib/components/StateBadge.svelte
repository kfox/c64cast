<script lang="ts">
  import type { SessionState } from "$lib/types";

  interface Props {
    state: SessionState;
    /** Dimmed when the socket is down, since the state shown is the last one
     *  heard. */
    stale?: boolean;
  }

  let { state, stale = false }: Props = $props();

  const tone: Record<SessionState, string> = {
    idle: "text-[var(--ink-dim)] border-[var(--edge)]",
    starting: "text-c64-yellow border-c64-yellow/50",
    running: "text-c64-green border-c64-green/50",
    stopping: "text-c64-yellow border-c64-yellow/50",
    error: "text-c64-red border-c64-red/60",
  };

  const busy = $derived(state === "starting" || state === "stopping");
</script>

<span
  class={[
    "inline-flex items-center gap-2 rounded-full border px-3 py-1",
    "font-mono text-xs tracking-wide uppercase",
    tone[state],
    stale && "opacity-50",
  ]}
>
  <span
    class={["size-2 rounded-full bg-current", busy && !stale && "animate-pulse"]}
    aria-hidden="true"
  ></span>
  {state}
</span>
