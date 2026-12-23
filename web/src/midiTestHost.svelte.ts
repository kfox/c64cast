/** `host` as a rune, so a test can change what a mounted screen reads. */
export function reactiveHost<T extends object>(host: T): T {
  const state = $state(host);
  return state;
}
