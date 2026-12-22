import type {
  ConfigForm,
  LiveTarget,
  MidiActionDoc,
  MidiFieldDoc,
  MidiHeard,
  MidiMapping,
  MidiTypeDoc,
} from "./types";

const SHORT_TYPE: Record<string, string> = { cc: "CC", note: "Note", pc: "Program", mmc: "MMC" };

/** One control on the controller: a profile holds at most one mapping of each. */
export function controlKey(control: { type: string; number: number }): string {
  return `${control.type}:${control.number}`;
}

export function controlName(type: string, number: number, types: MidiTypeDoc[]): string {
  const doc = types.find((t) => t.name === type);
  const named = doc?.number_names[doc.numbers.indexOf(number)];
  return `${SHORT_TYPE[type] ?? type} ${named ?? number}`;
}

export function heardKey(heard: MidiHeard): string {
  return controlKey({ type: heard.kind, number: heard.number });
}

/** A mapping of the control just touched, still without an action. */
export function blankMapping(heard: MidiHeard): MidiMapping {
  return { type: heard.kind, number: heard.number, action: "" };
}

export function numberInRange(type: string, number: number, types: MidiTypeDoc[]): boolean {
  const numbers = types.find((t) => t.name === type)?.numbers ?? [];
  if (numbers.length > 0) return numbers.includes(number);
  return Number.isInteger(number) && number >= 0 && number <= 127;
}

export function takesLatching(mapping: MidiMapping, action: MidiActionDoc | undefined): boolean {
  return mapping.type === "cc" && (action?.accepts_latching ?? false);
}

/** `mapping` with another action: what the old one needed goes, what was heard
 *  from this control is filled in, and any key neither knows about stays. */
export function withAction(
  mapping: MidiMapping,
  name: string,
  actions: MidiActionDoc[],
  heard: MidiHeard | null,
): MidiMapping {
  const from = actions.find((a) => a.name === mapping.action);
  const to = actions.find((a) => a.name === name);
  const next: MidiMapping = { ...mapping, action: name };
  for (const field of from?.fields ?? []) delete next[field.name];
  if (name === "transport.jog" && heard?.shape) {
    next.mode = heard.shape === "encoder" ? "rel" : "abs";
  }
  return withLatching(next, to, heard);
}

export function withLatching(
  mapping: MidiMapping,
  action: MidiActionDoc | undefined,
  heard: MidiHeard | null,
): MidiMapping {
  if (!takesLatching(mapping, action)) {
    const { latching: _dropped, ...rest } = mapping;
    return rest as MidiMapping;
  }
  if (heard === null || heard.latching === null) return mapping;
  return { ...mapping, latching: heard.latching };
}

/** `mapping` with `name` set, or left to its default when `value` is
 *  undefined. */
export function withField(mapping: MidiMapping, name: string, value: unknown): MidiMapping {
  const next = { ...mapping, [name]: value };
  if (value === undefined) delete next[name];
  return next;
}

/** What still has to be filled in before `mapping` can be added, or null. The
 *  host checks the whole profile again when it is saved. */
export function mappingProblem(
  mapping: MidiMapping,
  actions: MidiActionDoc[],
  types: MidiTypeDoc[],
): string | null {
  if (!numberInRange(mapping.type, mapping.number, types)) return "The number must be 0 to 127.";
  const action = actions.find((a) => a.name === mapping.action);
  if (!action) return "Choose what it does.";
  if (!action.types.includes(mapping.type)) return "This kind of control cannot do that.";
  for (const field of action.fields) {
    const problem = fieldProblem(field, mapping[field.name]);
    if (problem) return problem;
  }
  return null;
}

function fieldProblem(field: MidiFieldDoc, value: unknown): string | null {
  if (value === undefined || value === "") return field.required ? `Fill in: ${field.help}.` : null;
  if (field.kind === "int" || field.kind === "number") {
    const whole = field.kind === "number" || Number.isInteger(value);
    const above = field.lo === null || (value as number) >= field.lo;
    const below = field.hi === null || (value as number) <= field.hi;
    if (typeof value !== "number" || !whole || !above || !below) return `Check: ${field.help}.`;
  }
  return null;
}

/** `mappings` with `mapping` in it, in place of the one it was made from
 *  (`editing`, a control key) and of any other of the same control. */
export function withMapping(
  mappings: MidiMapping[],
  mapping: MidiMapping,
  editing: string | null,
): MidiMapping[] {
  const key = controlKey(mapping);
  const at = mappings.findIndex((m) => controlKey(m) === (editing ?? key));
  const kept = mappings.filter((m, i) => i === at || controlKey(m) !== key);
  if (at < 0) return [...kept, mapping];
  return kept.map((m) => (m === mappings[at] ? mapping : m));
}

export function withoutControl(mappings: MidiMapping[], key: string): MidiMapping[] {
  return mappings.filter((m) => controlKey(m) !== key);
}

/** What a mapping does, in the words the action list uses. */
export function describeMapping(mapping: MidiMapping, actions: MidiActionDoc[]): string {
  const action = actions.find((a) => a.name === mapping.action);
  const details = (action?.fields ?? [])
    .filter((f) => mapping[f.name] !== undefined)
    .map((f) => (f.kind === "target" ? String(mapping[f.name]) : `${f.name} ${mapping[f.name]}`));
  if (mapping.latching === true) details.push("latching");
  return [action?.help ?? String(mapping.action), ...details].join(" · ");
}

const LAYERED = /^(?:fx(\d+)|effect\[(\d+)\])\.(.+)$/;

/** A parameter's name and, for an effect parameter, the layer it is on. */
export function splitTarget(target: string): { base: string; layer: number } {
  const match = LAYERED.exec(target);
  if (!match) return { base: target, layer: 0 };
  return { base: `effect.${match[3]}`, layer: Number(match[1] ?? match[2]) };
}

export function joinTarget(base: string, layer: number): string {
  if (!base.startsWith("effect.") || layer === 0) return base;
  return `fx${layer}.${base.slice("effect.".length)}`;
}

export function targetLabel(target: LiveTarget): string {
  const name = target.target.slice(target.target.indexOf(".") + 1).replaceAll("_", " ");
  if (target.kind === "scalar" && target.lo !== null && target.hi !== null) {
    return `${name} (${target.lo} to ${target.hi})`;
  }
  return name;
}

export function grouped<T extends { group: string }>(items: T[]): [string, T[]][] {
  const groups = new Map<string, T[]>();
  for (const item of items) groups.set(item.group, [...(groups.get(item.group) ?? []), item]);
  return [...groups];
}

/** Why the configuration at hand would not use this controller's profile, or
 *  would use it differently than the list on screen suggests. */
export function profileNotices(
  form: ConfigForm | null,
  controller: { port: string; profile: string | null },
  inputs: string[],
): string[] {
  const fields = form?.sections.find((s) => s.name === "midi_control")?.fields ?? [];
  const setting = (name: string) => fields.find((f) => f.name === name);
  if (fields.length === 0) return [];

  const notices: string[] = [];
  if (setting("enabled")?.value !== true) {
    notices.push(
      "MIDI control is off in it, so no controller does anything. Turn on enabled under midi_control.",
    );
  }
  const wanted = setting("controller_profile")?.value;
  if (wanted === "off") {
    notices.push('It ignores saved profiles: set controller_profile to "auto" under midi_control.');
  } else if (typeof wanted === "string" && wanted !== "auto" && wanted !== controller.profile) {
    notices.push(
      `It loads the profile named "${wanted}" and not this one: set controller_profile to "auto" under midi_control.`,
    );
  }
  const port = setting("port")?.value;
  if (typeof port === "string" && port !== "" && port !== "default") {
    const named = (name: string) => name.toLowerCase().includes(port.toLowerCase());
    const opened = inputs.find(named);
    if (!named(controller.port)) {
      notices.push(`It listens to a MIDI port named "${port}", which is not this controller.`);
    } else if (inputs.includes(controller.port) && opened !== controller.port) {
      notices.push(
        `It listens to the first MIDI port named like "${port}", which is "${opened}". Put more of this controller's name in port under midi_control.`,
      );
    }
  } else if (inputs.length > 1 && inputs[0] !== controller.port) {
    notices.push(
      `It names no MIDI port, so it listens to the first one: "${inputs[0]}". Set port under midi_control.`,
    );
  }
  if (setting("cc_map")?.is_default === false) {
    notices.push(
      "It has a cc_map of its own. The built-in mappings are off, and where it maps the same control as this profile, its mapping wins.",
    );
  }
  return notices;
}
