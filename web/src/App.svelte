<script lang="ts">
  import { onDestroy, onMount } from "svelte";

  import { launch, launchIsUp, PreflightRefused } from "$lib/actions";
  import { Console } from "$lib/console.svelte";
  import Button from "$lib/components/Button.svelte";
  import { refDisplayLabel } from "$lib/configListLogic";
  import Diagnostics from "$lib/components/Diagnostics.svelte";
  import LogDrawer from "$lib/components/LogDrawer.svelte";
  import UpdateBanner from "$lib/components/UpdateBanner.svelte";
  import WritesElsewhere from "$lib/components/WritesElsewhere.svelte";
  import { configWrites } from "$lib/configWrites.svelte";
  import { drafts } from "$lib/drafts.svelte";
  import { describeError } from "$lib/errorsLogic";
  import { midiDrafts } from "$lib/midiDrafts.svelte";
  import { Router, type Screen } from "$lib/router.svelte";
  import ConfigScreen from "$lib/screens/Config.svelte";
  import LiveScreen from "$lib/screens/Live.svelte";
  import MidiScreen from "$lib/screens/Midi.svelte";
  import SessionScreen from "$lib/screens/Session.svelte";

  const host = new Console();
  const router = new Router();

  onMount(() => host.connect());
  onDestroy(() => {
    host.close();
    router.dispose();
  });

  const tabs = $derived<{ screen: Screen; label: string; unsaved?: number }[]>([
    { screen: "session", label: "Session" },
    { screen: "live", label: "Live" },
    { screen: "config", label: "Editor", unsaved: drafts.count },
    ...(host.readOnly
      ? []
      : [{ screen: "midi" as const, label: "MIDI", unsaved: midiDrafts.count }]),
  ]);

  // The one config every tab shares.
  let selectedConfig = $state("");
  let starting = $state(false);
  let drawerHeight = $state(0);

  $effect(() => {
    if (!selectedConfig && host.session?.config_ref) selectedConfig = host.session.config_ref;
  });

  $effect(() => {
    if (router.screen === "config" && router.tail) selectedConfig = router.tail;
  });

  $effect(() => {
    if (launchIsUp(host)) {
      host.launchedGeneration = null;
      router.go("live");
    }
  });

  const generation = $derived(host.session?.generation);
  $effect(() => {
    generation;
    configWrites.sessionStarted();
  });

  // The Session screen shows this one itself.
  const hostError = $derived(router.screen === "session" ? null : host.session?.last_error);

  const phase = $derived(host.session?.state ?? "idle");
  const running = $derived(phase === "running");
  const busy = $derived(starting || phase === "starting" || phase === "stopping");
  const canQuickStart = $derived(!host.readOnly && selectedConfig !== "" && !busy);

  function deselect(ref: string): void {
    if (selectedConfig === ref) selectedConfig = "";
  }

  async function quickStart(): Promise<void> {
    starting = true;
    try {
      await launch(host, selectedConfig);
    } catch (e) {
      host.launchProblem = {
        message: describeError(e),
        report: e instanceof PreflightRefused ? e.report : null,
      };
    } finally {
      starting = false;
    }
  }
</script>

<div
  class="mx-auto flex min-h-full max-w-5xl flex-col gap-4 p-4 sm:p-6"
  style:--drawer-height="{drawerHeight}px"
>
  <header class="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
    <h1 class="font-mono text-xl font-semibold tracking-tight">
      c64cast
      <span class="text-[var(--ink-dim)]">console</span>
    </h1>
    <p class="font-mono text-xs text-[var(--ink-dim)]">
      {#if host.connected}
        connected
      {:else if host.ready}
        reconnecting…
      {:else}
        connecting…
      {/if}
      {#if host.readOnly}
        · read-only
      {/if}
    </p>
  </header>

  <UpdateBanner />

  <nav class="flex flex-wrap items-center gap-1 border-b border-[var(--edge)]" aria-label="Screens">
    {#each tabs as tab (tab.screen)}
      <button
        onclick={() => router.go(tab.screen)}
        aria-current={router.screen === tab.screen ? "page" : undefined}
        class="-mb-px min-h-11 border-b-2 px-4 text-sm font-medium
               {router.screen === tab.screen
          ? 'border-[var(--accent)] text-[var(--ink)]'
          : 'border-transparent text-[var(--ink-dim)] hover:text-[var(--ink)]'}"
      >
        {tab.label}
        {#if tab.unsaved}
          <span
            class="ms-1 inline-block size-1.5 rounded-full bg-c64-yellow align-middle"
            title="{tab.unsaved} {tab.screen === 'midi' ? 'controller' : 'file'}{tab.unsaved === 1
              ? ''
              : 's'} with unsaved edits"
          ></span>
        {/if}
      </button>
    {/each}

    {#if !host.readOnly}
      <span class="ms-auto mb-1">
        <Button
          variant="primary"
          disabled={!canQuickStart}
          title={selectedConfig || "Pick a configuration first"}
          onclick={quickStart}
        >
          {running ? "Switch to" : "Start"}
          {#if selectedConfig}
            <span class="max-w-32 truncate font-mono">{refDisplayLabel(selectedConfig)}</span>
          {/if}
        </Button>
      </span>
    {/if}
  </nav>

  {#if host.launchProblem}
    <div
      class="flex items-start justify-between gap-3 rounded-lg border border-c64-red/50 px-3 py-2
             text-sm text-c64-red"
      role="alert"
    >
      <div class="min-w-0">
        <p>{host.launchProblem.message}</p>
        <Diagnostics diagnostics={host.launchProblem.report?.diagnostics ?? []} />
      </div>
      <Button onclick={() => (host.launchProblem = null)}>Dismiss</Button>
    </div>
  {/if}

  {#if hostError}
    <p class="rounded-lg border border-c64-red/50 px-3 py-2 text-sm break-words text-c64-red">
      {hostError}
    </p>
  {/if}

  <WritesElsewhere />

  <main class="flex-1">
    {#if router.screen === "config"}
      <ConfigScreen {host} {router} ondeleted={deselect} />
    {:else if router.screen === "live"}
      <LiveScreen {host} {router} />
    {:else if router.screen === "midi"}
      <MidiScreen {host} {router} config={selectedConfig} />
    {:else}
      <SessionScreen {host} {router} selected={selectedConfig} onselect={(ref) => (selectedConfig = ref)} />
    {/if}
  </main>

  <footer class="mb-[var(--drawer-height)] text-xs text-[var(--ink-dim)]">
    <a class="underline underline-offset-2" href="/perf">Performance console</a>
    <span aria-hidden="true"> · </span>
    <a
      class="underline underline-offset-2"
      href="https://kfox.github.io/c64cast/reference/07-inputs-and-outputs.html"
      rel="noreferrer">Documentation</a
    >
  </footer>
</div>

<LogDrawer lines={host.log} bind:height={drawerHeight} />
