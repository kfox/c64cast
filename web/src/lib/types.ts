/** Shapes the daemon sends, hand-written to mirror the Python that produces
 *  them. */

export type SessionState = "idle" | "starting" | "running" | "stopping" | "error";

/** `SessionStatus.as_dict()` in c64cast/app/serve.py, plus the log cursor
 *  web_api adds to it. */
export interface SessionStatus {
  state: SessionState;
  generation: number;
  config_path: string;
  /** `config_path` as a ref (`<root-label>/<relative>`), or null when that
   *  path isn't under any configured root — a quick-playback run, or one
   *  started from outside `[web].config_roots`. What the browser preselects
   *  as the running config. */
  config_ref: string | null;
  systems: string[];
  last_error: string | null;
  hardware_wait_s: number;
  log_seq: number;
}

/** One record from `SessionLogBuffer`. */
export interface LogLine {
  seq: number;
  t: number;
  level: string;
  name: string;
  message: string;
  generation: number;
}

/** One `.toml` under one of `[web].config_roots`. `path` is the ref the API
 *  addresses it by — `<root-label>/<relative>`, never a filesystem path. */
export interface ConfigFile {
  path: string;
  root: string;
  /** `path` with the root label stripped — what the list displays (the
   *  `.toml` suffix is stripped by the client, subdirectories kept). */
  rel: string;
  name: string;
  size: number;
  mtime: number;
  /** True under the packaged-examples root: readable and copyable, never
   *  writable or deletable. */
  readonly: boolean;
}

export interface ConfigRoot {
  label: string;
  path: string;
  readonly: boolean;
}

export interface ConfigIndex {
  roots: ConfigRoot[];
  files: ConfigFile[];
  truncated: boolean;
}

/** One entry from `GET /api/media` (`media_store.py`) — a file or a directory
 *  that could go straight into a scene's `file =` field. `spec` is built from
 *  its root exactly as configured (a `~` stays a `~`), not a synthetic ref.
 *  A viewer reads it relative to its root instead, and `MediaIndex.roots`
 *  empty. */
export interface MediaEntry {
  spec: string;
  name: string;
  is_dir: boolean;
  size: number;
  mtime: number;
}

export interface MediaIndex {
  kind: string;
  roots: string[];
  entries: MediaEntry[];
  truncated: boolean;
}

/** `PUT /api/media/{name}` — what landed on disk. `spec` is the value to
 *  write into the scene's `file =` field, built the same way `MediaEntry.spec`
 *  is. `renamed` is true when `name` was already taken and the upload was
 *  given a `-2`-style name instead — never an overwrite. */
export interface MediaUploaded {
  spec: string;
  name: string;
  kind: string;
  bytes: number;
  renamed: boolean;
}

/** `GET /api/library` — favorites + recently-launched configs, shared across
 *  every browser or phone pointed at this host (`console_library.py`). */
export interface LibraryEntry {
  ref: string;
  at: number;
}

export interface LibraryState {
  favorites: string[];
  recents: LibraryEntry[];
}

/** `GET /api/screen`. `systems` maps a running system's name to whether that
 *  machine can stream its own VIC output — false on an Ultimate II+, which is
 *  a cartridge in someone else's C64, and on a TeensyROM+. Empty when nothing
 *  is running or the host has the screen turned off, which `fps: 0` says. */
export interface ScreenAvailability {
  systems: Record<string, boolean>;
  fps: number;
}

/** `POST /api/viewer-link`. `path` is origin-relative — the host cannot know
 *  which of its addresses this browser reached it on. `minted` is true the
 *  first time, when the token did not exist until it was asked for. */
export interface ViewerLink {
  token: string;
  path: string;
  minted: boolean;
}

/** `"full"` may write; `"viewer"` may only watch. Null when the host runs
 *  without authentication, which `[web]` never does. */
export type Role = "full" | "viewer" | null;

/** One field of one config section, from `introspect.as_dict()`. `apply` is
 *  the reason this app reads introspection rather than the committed JSON
 *  schema, which drops it along with `applies_to`. */
export interface FieldDoc {
  name: string;
  type: string;
  default: unknown;
  required: boolean;
  help: string;
  choices: string[];
  /** Scene types this field means anything for; empty is "all of them". */
  applies_to: string[];
  apply: "live" | "rebuild";
  /** The named set this field's string values come from, when it is small
   *  enough to offer whole. `"c64color"` is the sixteen palette entries, which
   *  `choices` cannot say because the field takes an index as well. */
  vocabulary: string;
}

/** One C64 color, from `introspect.palette_swatches()`. `name` is the
 *  spelling to write into a config; `label` the one to show. */
export interface Swatch {
  index: number;
  name: string;
  label: string;
  hex: string;
}

export interface SectionDoc {
  name: string;
  help: string;
  /** Whether a running session's *reload* picks this section up, or it takes a
   *  restart. `FieldDoc.apply` answers the narrower question of whether a
   *  change lands without even a scene rebuild; this is the one the form has to
   *  answer at the moment somebody saves. */
  reload: boolean;
  fields: FieldDoc[];
}

export interface SceneTypeDoc {
  name: string;
  help: string;
  displays: string[];
  fields: FieldDoc[];
  /** Which `media_store.py` kind(s) this type's `file =` field browses —
   *  `[]` for a type with no `file =` at all. Rides on the scene type rather
   *  than the field because the same field means videos on `video` and .sid
   *  files on `waveform`. */
  media_kinds: string[];
}

export interface ParamDoc {
  name: string;
  type: string;
  default: unknown;
  required: boolean;
  help: string;
}

export interface OverlayDoc {
  name: string;
  help: string;
  params: ParamDoc[];
}

/** `GET /api/introspect`. `modes` arrives too and stays untyped here.
 *  The Tune panel reads the resolved knobs off the state feed (`LiveKnob`);
 *  `live_targets`, the unfiltered catalog, is what a MIDI mapping picks from. */
export interface Introspection {
  sections: SectionDoc[];
  scene_types: SceneTypeDoc[];
  overlays: OverlayDoc[];
  /** The sixteen C64 colors, in the host's *live* table — a host that has
   *  matched the machine's own palette offers the colors it really emits. */
  palette: Swatch[];
  live_targets: LiveTarget[];
  midi_actions: MidiActionDoc[];
  midi_types: MidiTypeDoc[];
}

/** A field's loaded value. `is_default` is the same comparison
 *  `config_serialize` makes when deciding whether a field is worth writing,
 *  which is what powers "only show what I've changed". */
export interface FormField {
  name: string;
  value: unknown;
  /** What the field falls back to when this file says nothing — the machine
   *  settings layer, not the dataclass default `FieldDoc.default` carries. It
   *  is what a `reset` edit leaves behind, so a form can show that before
   *  asking for one. */
  baseline: unknown;
  is_default: boolean;
}

export interface FormSection {
  name: string;
  fields: FormField[];
}

export interface FormScene {
  type: string;
  name: string;
  fields: FormField[];
  overlays: unknown[];
}

export interface ConfigForm {
  sections: FormSection[];
  scenes: FormScene[];
}

/** A key the loader did not recognize — a typo, or a field from a newer
 *  version. `hint` carries the loader's own suggestion when it has one, and is
 *  null when all it can say is that the key is unknown. */
export interface UnknownKey {
  section: string;
  key: string;
  hint: string | null;
}

/** `GET /api/configs/{ref}`. A file that will not parse still comes back with
 *  its `text` and an `error`; `form` is null for that and for an ensemble
 *  master, which `config_serialize` refuses to describe by design. */
export interface ConfigDetail {
  path: string;
  abs_path: string;
  text: string;
  size: number;
  mtime: number;
  kind: "config" | "ensemble";
  systems: string[];
  unknown_keys: UnknownKey[];
  error: string | null;
  form: ConfigForm | null;
}

/** A setting that came from a layer *under* the file being edited — the
 *  machine settings. Present on a failed report only, and only when the failure
 *  named a key this file does not set, which is the case where the error would
 *  otherwise send the reader hunting through the wrong file. `error` is set
 *  instead of `key` when the settings file itself will not parse. */
export interface LayerNote {
  path: string;
  section: string;
  key: string;
  value?: unknown;
  error: string | null;
}

/** One problem `doctor.validate_load_result` found — the collect-all offline
 *  check `--doctor --skip-probe` runs, reachable here as the `diagnostics` on
 *  a pre-flight report. */
export interface Diagnostic {
  level: "ok" | "warn" | "error";
  category: string;
  subject: string;
  message: string;
  hint: string | null;
}

/** `POST /api/configs/{ref}/validate`, and the body of the 422 a refused save
 *  answers with. `diagnostics` is only ever populated by a pre-flight check
 *  (an absent `text`, meaning "the file on disk") — a check of unsaved text
 *  has no environment to run the collect-all pass against. */
export interface ValidationReport {
  ok: boolean;
  error: string | null;
  messages: string[];
  unknown_keys: UnknownKey[];
  systems: string[];
  layers: LayerNote[];
  warnings: Warning[];
  diagnostics: Diagnostic[];
}

/** Something that loads but will bite — media a scene names that isn't on this
 *  host. Never a refusal: a path may be filled in before showtime, or name a
 *  file on another machine in an ensemble. `scene` and `field` are null on a
 *  warning about the show rather than about one place in it, which is what a
 *  scene added before its media is. */
export interface Warning {
  system: string;
  scene: number | null;
  field: string | null;
  detail: string;
}

/** `PUT /api/configs/{ref}`. `backup` names the dotfile sibling holding what
 *  was replaced, or is null when there was nothing there to keep. */
export interface ConfigWritten {
  ok: boolean;
  path: string;
  abs_path: string;
  bytes: number;
  backup: string | null;
  unknown_keys: UnknownKey[];
  systems: string[];
  warnings: Warning[];
}

/** One field edit for `PATCH /api/configs/{ref}`. Names a `section` or a
 *  `scene` by index — never both — and carries either a `value` or `reset`,
 *  which puts the field back to what the layer underneath the file says. The
 *  server composes the TOML from these, so nothing here writes TOML. */
export interface ConfigEdit {
  section?: string;
  scene?: number;
  field: string;
  value?: unknown;
  reset?: boolean;
}

/** `PATCH /api/configs/{ref}` — a write, plus what the server made of the
 *  edits and the text it composed from them. */
export interface ConfigPatched extends ConfigWritten {
  edits: ConfigEdit[];
  text: string;
}

/** A scene added, removed or reordered — a structural change to the file
 *  rather than a new value for a field, so it reports which index changed
 *  rather than a list of edits. `scene.added` is where the new one landed;
 *  `scene.moved`/`scene.to` are the reorder's from/to indices. */
export interface SceneChanged extends ConfigWritten {
  scene: {
    added?: number;
    removed?: number;
    moved?: number;
    to?: number;
    type: string;
    name?: string | null;
    copied_from?: number | null;
  };
  text: string;
}

/** One system's beat grid, from `perf_console._tempo_dict`. The two phases are
 *  sampled against a single instant so a client can extrapolate from them. */
export interface TempoState {
  bpm: number;
  running: boolean;
  source: string;
  beats_per_bar: number;
  beat_phase: number;
  bar_phase: number;
}

/** One configured clip slot, with the state the bridge stamps on it. */
export interface Clip {
  slot: number;
  name: string;
  type: string | null;
  pad: number | null;
  pad_type: string;
  launch: string;
  quantize: string;
  loop: boolean;
  state: "active" | "armed" | "loaded";
}

/** The clip waiting on a quantize boundary. `beats_remaining` is null when the
 *  clock is stopped — nothing to count in, the launch is immediate. */
export interface ArmedClip {
  slot: number;
  quantize: string;
  beats_remaining: number | null;
}

/** What a slider needs: a named number, its declared range, and where in that
 *  range it currently sits. Both live-tune surfaces produce it — the effect
 *  rack from a layer's `LIVE_PARAMS`, the tune panel from a scalar `LiveKnob` —
 *  so they share one control. */
export interface Knob {
  name: string;
  value: number;
  min: number;
  max: number;
  norm: number;
}

/** One declared `LIVE_PARAMS` field of an effect layer. */
export type FxParam = Knob;

export interface FxLayer {
  index: number;
  name: string;
  enabled: boolean;
  mod_source: string;
  params: FxParam[];
}

/** One live-tune knob the *current scene* actually has, from
 *  `perf_console._live_dict`. The host tries every target
 *  `introspect.live_targets()` declares against the running scene and sends
 *  only the ones that resolve, so a rendered control always writes somewhere.
 *  `min`/`max`/`norm` come with a scalar, `choices` with a choice.
 *  `vocabulary` mirrors `FieldDoc.vocabulary` — `"c64color"` (border/
 *  background, Live DJ/VJ Phase 7) swaps the `<select>` for swatches. */
export interface LiveKnob {
  target: string;
  group: string;
  name: string;
  kind: "scalar" | "choice";
  value: number | string | null;
  min?: number;
  max?: number;
  norm?: number;
  choices?: string[];
  vocabulary?: string;
}

/** The A/B loop machine's state (Live DJ/VJ Phase 7), content-seconds like
 *  `TransportState.position`. `"none"` before a mark, `"armed"` after A,
 *  `"active"` once B closes it and it starts looping. */
export interface LoopState {
  state: "none" | "armed" | "active";
  a: number | null;
  b: number | null;
}

/** The current scene's DJ transport surface, from `perf_console._transport_dict`.
 *  Null on `PerfSystem` for a scene that declares none (a generator, a
 *  picture, a scope) — the console renders no transport bar rather than one
 *  that writes nowhere. `duration` is null for a scene with no fixed length. */
export interface TransportState {
  position: number;
  duration: number | null;
  frozen: boolean;
  loop: LoopState;
  /** Pad numbers holding a saved loop preset for the current video. */
  loop_slots: number[];
}

/** One knob change the running show is holding: where it started, where it is
 *  now, and where a save-back would write it. `field` is the config field's own
 *  name and `scene` says which part of the file carries it — null for `[color]`,
 *  otherwise the index of the `[[scenes]]` block. `field` is null when nothing
 *  carries it at all, and such a change is still listed. `key` identifies the
 *  row to the host, and is not the target: the same per-scene knob turned
 *  during two scenes is two rows. */
export interface TuneChange {
  key: string;
  target: string;
  old: number | string | null;
  new: number | string | null;
  field: string | null;
  scene: number | null;
}

/** `LiveKnob[]` is what can be turned; this is what *has* been, from
 *  `perf_console._tuned_dict`. `snippet` replaces it for a run with no config
 *  file to write to. */
export interface TunedState {
  changes: TuneChange[];
  savable: number;
  config_path: string;
  /** `config_path`'s bare filename, no directory and no `.toml` — the same
   *  spelling `refDisplayLabel` gives a config everywhere else. `""` for a
   *  quick-playback run with no file. */
  config_name: string;
  snippet?: string;
}

/** `POST /api/session/live-tune`. The store's own patch report, plus which
 *  targets went into the file and which were left in the record because no
 *  config field carries them. */
export interface LiveTuneSaved extends ConfigPatched {
  saved: string[];
  kept_out: string[];
}

/** One scene in the running playlist, for a console that offers a jump.
 *  `duration_s` is null for a scene that runs until its source ends. */
export interface SceneRow {
  index: number;
  name: string;
  duration_s: number | null;
  is_current: boolean;
}

/** One system's whole performance state — `perf_console._system_state`. */
export interface PerfSystem {
  name: string;
  current_scene: string | null;
  scene_index: number;
  paused: boolean;
  scenes: SceneRow[];
  tempo: TempoState;
  active_slot: number | null;
  armed: ArmedClip | null;
  clips: Clip[];
  effects: FxLayer[];
  live: LiveKnob[];
  tuned: TunedState;
  /** Slots that hold a saved look, so a recall pad lights only when there is
   *  something to recall. */
  looks: number[];
  /** The current scene's DJ transport (freeze/scrub/rw/ff/A-B loop), or null
   *  for a scene that has none. */
  transport: TransportState | null;
}

/** A frame off `/api/ws`: the performance console's payload with the
 *  supervisor bolted on. Only the keys this app reads are named; the rest
 *  arrive untouched for the screens that will. */
export interface StateFrame {
  role?: Role;
  session?: SessionStatus;
  log?: LogLine[];
  multi?: boolean;
  systems?: PerfSystem[];
  [key: string]: unknown;
}

/** `GET /api/update` — the last recorded PyPI check
 *  (`c64cast/app/update_state.py`), for the update banner. `checked` is
 *  false only when no check has ever run; `newer` is null when no check has
 *  ever answered (PyPI unreachable, or an unparsable version).
 *
 *  `checked_at` is the last *attempt* and `unanswered_since` the moment PyPI
 *  stopped answering (null while it still does) — a failed check keeps the
 *  last real answer, so the pair is what says how old that answer is. */
export interface UpdateState {
  checked: boolean;
  checked_at?: number;
  running_version: string;
  latest_version?: string | null;
  newer?: boolean | null;
  unanswered_since?: number | null;
  /** The pending release's `requires_python` when this host's interpreter
   *  falls outside it — judged on the host, which knows its own Python —
   *  else null. `c64cast --upgrade` cannot install such a release. */
  needs_python?: string | null;
  running_python?: string;
  /** How long without an answer the host considers too long. Sent by the
   *  host rather than hard-coded here, so the console and `c64cast
   *  --motd-line` agree by construction; a response without it is simply
   *  never called stale. */
  stale_after_days?: number;
}

/** One key a cc_map entry takes beside its type, number and action. */
export interface MidiFieldDoc {
  name: string;
  kind: "int" | "number" | "choice" | "bool" | "target";
  help: string;
  required: boolean;
  choices: (string | number)[];
  lo: number | null;
  hi: number | null;
  default: unknown;
}

export interface MidiActionDoc {
  name: string;
  group: string;
  help: string;
  types: string[];
  fields: MidiFieldDoc[];
  accepts_latching: boolean;
  hint: string;
}

export interface MidiTypeDoc {
  name: string;
  help: string;
  /** Empty for the usual 0 to 127. */
  numbers: number[];
  number_names: string[];
}

export interface LiveTarget {
  target: string;
  group: string;
  kind: "scalar" | "choice";
  lo: number | null;
  hi: number | null;
}

/** A cc_map entry, as the profile stores it. Keys the console does not know
 *  are carried along. */
export interface MidiMapping {
  type: string;
  number: number;
  action: string;
  latching?: boolean;
  [key: string]: unknown;
}

export type MidiFeedback = Record<string, unknown>;

export interface MidiController {
  port: string;
  /** The profile's file name, null while it has none. */
  profile: string | null;
  /** The port the profile was learned from, when that is not this one. */
  learned_as: string;
  mappings: MidiMapping[];
  feedback: MidiFeedback | null;
  problem: string | null;
}

export interface MidiPadLight {
  name: string;
  help: string;
  hi: number;
  default: number;
}

export interface MidiOverview {
  available: boolean;
  problem: string | null;
  inputs: string[];
  outputs: string[];
  controllers: MidiController[];
  pad_lights: MidiPadLight[];
  /** The port the running show's controls come from. */
  held_port: string | null;
}

export interface MidiHeard {
  kind: string;
  number: number;
  value: number | null;
  shape: "button" | "knob" | "encoder" | null;
  latching: boolean | null;
  ask: "finger_off" | "press_again" | null;
}

export interface MidiLearnState {
  id: string;
  /** Why the session is over, null while it is not. */
  ended: string | null;
  heard: MidiHeard | null;
}
