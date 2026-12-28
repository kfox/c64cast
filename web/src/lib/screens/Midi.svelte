<script lang="ts">
  import { onDestroy, untrack } from "svelte";

  import { launch } from "$lib/actions";
  import { api, ApiError } from "$lib/api";
  import Button from "$lib/components/Button.svelte";
  import MidiMappingForm from "$lib/components/MidiMappingForm.svelte";
  import MidiPadLights from "$lib/components/MidiPadLights.svelte";
  import { refDisplayLabel } from "$lib/configListLogic";
  import type { Console } from "$lib/console.svelte";
  import { describeError } from "$lib/errorsLogic";
  import { documentation, type DocIndex } from "$lib/introspect";
  import { midiDrafts } from "$lib/midiDrafts.svelte";
  import { MidiLearn } from "$lib/midiLearn.svelte";
  import {
    blankMapping,
    controlKey,
    controlName,
    describeMapping,
    heardKey,
    profileNotices,
    withLatching,
    withMapping,
    withoutControl,
  } from "$lib/midiMapLogic";
  import type { Router } from "$lib/router.svelte";
  import type { ConfigForm, MidiFeedback, MidiMapping, MidiOverview } from "$lib/types";

  interface Props {
    host: Console;
    router: Router;
    /** The configuration every tab shares, which decides whether a show would
     *  use the profile at all. */
    config: string;
  }

  let { host, router, config }: Props = $props();

  const learn = new MidiLearn();

  let overview = $state<MidiOverview | null>(null);
  let docs = $state<DocIndex | null>(null);
  let configForm = $state<ConfigForm | null>(null);
  let problem = $state("");
  let readProblem = $state("");
  /** The run that was up when the profile was saved, null while the draft on
   *  screen is not the saved one. */
  let savedDuring = $state<{ generation: number | undefined } | null>(null);
  let busy = $state(false);
  let askingToBorrow = $state(false);

  /** The mapping in the form, and the control key it was opened from when it
   *  is one already in the list. */
  let mapping = $state<MidiMapping | null>(null);
  let editing = $state<string | null>(null);
  /** Focused by Edit, because on a phone the form is above the list and off
   *  the screen. */
  let formHeading = $state<HTMLElement>();

  const actions = $derived(docs?.midiActions ?? []);
  const types = $derived(docs?.midiTypes ?? []);
  const running = $derived(host.session?.state === "running");
  const outdated = $derived(running && savedDuring?.generation === host.session?.generation);
  const runningRef = $derived(host.session?.config_ref ?? "");

  const controller = $derived(overview?.controllers.find((c) => c.port === midiDrafts.port));
  const connected = $derived(overview?.inputs.includes(midiDrafts.port) ?? false);
  const draft = $derived(midiDrafts.of(midiDrafts.port));
  const mappings = $derived(draft?.mappings ?? controller?.mappings ?? []);
  const feedback = $derived({ ...controller?.feedback, ...draft?.feedback });
  const notices = $derived(
    controller ? profileNotices(configForm, controller, overview?.inputs ?? []) : [],
  );

  const heardMapping = $derived(
    learn.heard && mappings.find((m) => controlKey(m) === heardKey(learn.heard!)),
  );
  const mappingKey = $derived(mapping && controlKey(mapping));
  const heardHere = $derived(
    learn.heard && heardKey(learn.heard) === mappingKey ? learn.heard : null,
  );
  const heardElsewhere = $derived(
    learn.heard && mapping?.action && heardKey(learn.heard) !== mappingKey ? learn.heard : null,
  );
  const replaced = $derived(
    mappingKey === null || mappingKey === editing
      ? undefined
      : mappings.find((m) => controlKey(m) === mappingKey),
  );

  const shows = $derived(`${host.session?.state} ${host.session?.generation}`);
  $effect(() => {
    shows;
    if (!host.readOnly) void refresh();
  });

  $effect(() => {
    const ref = config;
    configForm = null;
    if (ref === "" || host.readOnly) return;
    api
      .config(ref)
      .then((detail) => {
        if (ref === config) configForm = detail.form;
      })
      .catch(() => {});
  });

  // The form follows whatever was touched last until it has an action; after
  // that a brushed control only offers to take its place.
  $effect(() => {
    const heard = learn.heard;
    if (!heard) return;
    untrack(() => {
      if (!mapping?.action) {
        if (heardKey(heard) !== mappingKey) mapping = blankMapping(heard);
      } else if (heardKey(heard) === mappingKey) {
        const action = actions.find((a) => a.name === mapping?.action);
        mapping = withLatching(mapping, action, heard);
      }
    });
  });

  onDestroy(() => learn.stop());

  /** Returns whether the host answered. */
  async function refresh(): Promise<boolean> {
    try {
      [overview, docs] = await Promise.all([api.midi(), documentation()]);
      readProblem = "";
      if (!overview.controllers.some((c) => c.port === midiDrafts.port)) {
        choose(overview.held_port ?? overview.controllers[0]?.port ?? "");
      }
      return true;
    } catch (e) {
      readProblem = describeError(e);
      return false;
    }
  }

  function choose(port: string): void {
    learn.stop();
    closeForm();
    askingToBorrow = false;
    savedDuring = null;
    problem = "";
    midiDrafts.port = port;
  }

  async function startLearning(borrow: boolean): Promise<void> {
    if (!borrow && overview?.held_port === midiDrafts.port) {
      askingToBorrow = true;
      return;
    }
    askingToBorrow = false;
    savedDuring = null;
    if (!(await learn.start(midiDrafts.port, borrow))) await refresh();
  }

  function closeForm(): void {
    mapping = null;
    editing = null;
    learn.forget();
  }

  function edit(entry: MidiMapping): void {
    const heard = learn.heard && heardKey(learn.heard) === controlKey(entry) ? learn.heard : null;
    mapping = withLatching({ ...entry }, actions.find((a) => a.name === entry.action), heard);
    editing = controlKey(entry);
    formHeading?.focus();
  }

  function addByHand(): void {
    mapping = { type: types[0]?.name ?? "cc", number: 0, action: "" };
    editing = null;
  }

  function change(next: MidiMapping[], lights: MidiFeedback | null = draft?.feedback ?? null): void {
    savedDuring = null;
    midiDrafts.set(midiDrafts.port, { mappings: next, feedback: lights });
  }

  function submit(): void {
    if (!mapping) return;
    change(withMapping(mappings, $state.snapshot(mapping) as MidiMapping, editing));
    closeForm();
  }

  function remove(entry: MidiMapping): void {
    if (editing === controlKey(entry)) closeForm();
    change(withoutControl(mappings, controlKey(entry)));
  }

  function discard(): void {
    closeForm();
    midiDrafts.clear(midiDrafts.port);
  }

  async function save(): Promise<void> {
    const port = midiDrafts.port;
    const sent = draft;
    busy = true;
    problem = "";
    try {
      await api.saveMidiProfile(port, mappings, sent?.feedback ?? undefined);
      const generation = host.session?.generation;
      if ((await refresh()) && midiDrafts.of(port) === sent) {
        midiDrafts.clear(port);
        if (midiDrafts.port === port) savedDuring = { generation };
      }
    } catch (e) {
      problem = e instanceof ApiError ? e.message : describeError(e);
    } finally {
      busy = false;
    }
  }

  async function restart(): Promise<void> {
    learn.stop();
    busy = true;
    problem = "";
    try {
      await launch(host, runningRef);
    } catch (e) {
      problem = describeError(e);
    } finally {
      busy = false;
    }
  }
</script>

<svelte:window onpagehide={() => learn.stop()} />

{#if host.readOnly}
  <section class="panel min-w-0 p-5">
    <h2 class="mb-2 text-lg font-semibold">MIDI controllers</h2>
    <p class="text-sm text-[var(--ink-dim)]">
      This console holds a read-only token, which cannot see or change controller mappings.
    </p>
  </section>
{:else}
  <div class="grid gap-4 lg:grid-cols-2">
    <section class="panel min-w-0 space-y-4 p-5 lg:col-span-2">
      <div>
        <h2 class="text-lg font-semibold">MIDI controllers</h2>
        <p class="text-sm text-[var(--ink-dim)]">
          These are plugged into the computer that runs c64cast, not the one showing this page.
        </p>
      </div>

      {#each new Set([problem, readProblem].filter(Boolean)) as message (message)}
        <p class="rounded-lg border border-c64-red/50 px-3 py-2 text-sm break-words text-c64-red" role="alert">
          {message}
        </p>
      {/each}
      {#if overview?.problem}
        <p class="rounded-lg border border-c64-yellow/50 px-3 py-2 text-sm break-words">
          {overview.problem}
        </p>
      {/if}

      {#if overview === null}
        {#if !readProblem}<p class="text-sm text-[var(--ink-dim)]">Loading…</p>{/if}
      {:else}
        <div class="flex flex-wrap items-end gap-2">
          {#if overview.controllers.length > 0}
            <label class="min-w-0 flex-1 basis-60 text-sm">
              <span class="mb-1 block text-[var(--ink-dim)]">Controller</span>
              <select
                class="min-h-11 w-full min-w-0 rounded-lg border border-[var(--edge)] bg-[var(--surface)] px-3"
                value={midiDrafts.port}
                onchange={(e) => choose(e.currentTarget.value)}
              >
                {#each overview.controllers as option (option.port)}
                  <option value={option.port}>
                    {option.port}{overview.inputs.includes(option.port) ? "" : " (not connected)"}
                  </option>
                {/each}
              </select>
            </label>
          {:else if !overview.problem}
            <p class="flex-1 basis-60 text-sm">
              No MIDI controller found. Plug one in, then press Look again.
            </p>
          {/if}
          <Button onclick={() => void refresh()}>Look again</Button>
        </div>
      {/if}

      {#if controller?.learned_as}
        <p class="text-sm text-[var(--ink-dim)]">
          These mappings come from the profile of “{controller.learned_as}”, the closest name. Saving
          gives this controller a profile of its own.
        </p>
      {/if}
      {#if controller?.problem}
        <p class="rounded-lg border border-c64-yellow/50 px-3 py-2 text-sm break-words">
          A show would not use this profile: {controller.problem}
        </p>
      {/if}
      {#if controller && notices.length > 0}
        <div class="rounded-lg border border-c64-yellow/50 px-3 py-2 text-sm">
          <p>
            About <span class="font-mono break-all">{refDisplayLabel(config)}</span>, the selected
            configuration:
          </p>
          <ul class="my-1 list-disc space-y-1 ps-5">
            {#each notices as notice (notice)}<li>{notice}</li>{/each}
          </ul>
          <button class="min-h-9 underline underline-offset-2" onclick={() => router.go("config", config)}>
            Open it in the Editor
          </button>
        </div>
      {/if}
    </section>

    {#if controller}
      <section class="panel min-w-0 space-y-4 p-5">
        <h2 class="text-lg font-semibold outline-none" tabindex="-1" bind:this={formHeading}>Map a control</h2>

        {#if askingToBorrow}
          <div class="space-y-3 rounded-lg border border-c64-yellow/50 p-3 text-sm" role="alert">
            <p>
              The running show is using this controller. While you learn, the show ignores it: your
              presses teach this page and do nothing else. The show itself keeps playing, and
              answers the controller again when you stop.
            </p>
            <div class="flex flex-wrap gap-2">
              <Button variant="primary" onclick={() => void startLearning(true)}>Learn anyway</Button>
              <Button onclick={() => (askingToBorrow = false)}>Not now</Button>
            </div>
          </div>
        {:else}
          <div class="flex flex-wrap gap-2">
            {#if learn.listening}
              <Button onclick={() => learn.stop()}>Stop learning</Button>
            {:else}
              <Button
                variant={mapping ? "default" : "primary"}
                disabled={!connected || !overview?.available}
                onclick={() => void startLearning(false)}
              >
                Learn
              </Button>
            {/if}
            {#if !mapping}
              <Button onclick={addByHand}>Enter by hand</Button>
            {/if}
          </div>
        {/if}
        {#if !connected}
          <p class="text-sm text-[var(--ink-dim)]">
            This controller is not connected, so it cannot be learned from. Its mappings can still
            be edited.
          </p>
        {/if}

        <div aria-live="polite" class="space-y-2 text-sm">
          {#if learn.problem}
            <p class="text-c64-yellow">{learn.problem}</p>
          {/if}
          {#if learn.listening && !learn.heard}
            <p>Listening. Press a button or turn a knob on the controller.</p>
          {:else if learn.heard}
            {const heard = $derived(learn.heard)}
            <p>
              Heard <strong>{controlName(heard.kind, heard.number, types)}</strong>{heard.shape
                ? `, ${heard.shape === "encoder" ? "an endless encoder" : `a ${heard.shape}`}`
                : ""}{heard.latching === null
                ? ""
                : heard.latching
                  ? " that latches"
                  : " that is on while you hold it"}.
              {#if heardMapping}
                Now: {describeMapping(heardMapping, actions)}.
              {/if}
            </p>
            {#if heard.ask === "finger_off"}
              <div class="flex flex-wrap items-center gap-3">
                <span>Let go of the button. Is your finger off it?</span>
                <Button onclick={() => learn.fingerOff()}>Yes, it is off</Button>
              </div>
            {:else if heard.ask === "press_again"}
              <p>Tap it once more, quickly, to show how it works.</p>
            {/if}
          {/if}
        </div>
        {#if heardElsewhere}
          <Button onclick={() => ((editing = null), (mapping = blankMapping(heardElsewhere)))}>
            Map {controlName(heardElsewhere.kind, heardElsewhere.number, types)} instead
          </Button>
        {/if}

        {#if mapping}
          <MidiMappingForm
            {mapping}
            heard={heardHere}
            {actions}
            {types}
            targets={docs?.liveTargets ?? []}
            replaces={replaced ? describeMapping(replaced, actions) : null}
            editing={editing !== null}
            onchange={(next) => (mapping = next)}
            onsubmit={submit}
            oncancel={closeForm}
          />
        {/if}
      </section>

      <section class="panel min-w-0 space-y-4 p-5">
        <h2 class="text-lg font-semibold">Mappings</h2>
        {#if mappings.length === 0}
          <p class="text-sm text-[var(--ink-dim)]">
            None yet. The built-in mappings apply, unless the configuration has a cc_map of its own.
          </p>
        {:else}
          <ul class="divide-y divide-[var(--edge)]">
            {#each mappings as entry, i (i)}
              {const name = $derived(controlName(entry.type, entry.number, types))}
              <li
                class="flex flex-wrap items-center gap-x-3 gap-y-1 py-2
                       {entry === heardMapping ? 'bg-[var(--panel-alt)]' : ''}"
              >
                <span class="w-24 shrink-0 font-mono text-sm">{name}</span>
                <span class="min-w-0 flex-1 basis-40 text-sm break-words">
                  {describeMapping(entry, actions)}
                </span>
                <span class="flex shrink-0 gap-3 text-sm">
                  <button
                    class="min-h-9 underline underline-offset-2"
                    aria-label="Edit {name}"
                    onclick={() => edit(entry)}>Edit</button
                  >
                  <button
                    class="min-h-9 text-c64-red underline underline-offset-2"
                    aria-label="Remove {name}"
                    onclick={() => remove(entry)}>Remove</button
                  >
                </span>
              </li>
            {/each}
          </ul>
        {/if}

        <MidiPadLights
          fields={overview?.pad_lights ?? []}
          outputs={overview?.outputs ?? []}
          {feedback}
          onchange={(changed) => change(mappings, { ...draft?.feedback, ...changed })}
        />

        <div class="flex flex-wrap items-center gap-2">
          <Button variant="primary" disabled={!draft || busy} onclick={() => void save()}>Save</Button>
          {#if draft}
            <Button disabled={busy} onclick={discard}>Discard changes</Button>
            <span class="text-sm text-[var(--ink-dim)]">Not saved yet.</span>
          {/if}
        </div>
        {#if savedDuring && !draft}
          <div class="space-y-2 text-sm" role="status">
            <p>
              Saved. A show loads its controller mappings when it starts{outdated
                ? ", so the running one keeps the old ones until you restart it."
                : "."}
            </p>
            {#if outdated && runningRef}
              <Button disabled={busy || host.busy} onclick={() => void restart()}>
                Restart the show
              </Button>
            {/if}
          </div>
        {/if}
      </section>
    {/if}
  </div>
{/if}
