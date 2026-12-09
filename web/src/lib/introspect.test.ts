import { describe, expect, it } from "vitest";

import { fieldKinds, kindHolding, kindHolds } from "./introspect";

describe("kindHolding", () => {
  const fromHost = (json: string): unknown => JSON.parse(json);

  it("finds the number box for a float that arrives without its decimal", () => {
    expect(kindHolding(fieldKinds("float"), fromHost("120"))).toBe("float");
    expect(kindHolding(fieldKinds("float | None"), fromHost("1"))).toBe("float");
    expect(kindHolding(fieldKinds("str | float"), fromHost("1"))).toBe("float");
  });

  it("opens a union on the half its value already is", () => {
    expect(kindHolding(fieldKinds("str | float"), "auto")).toBe("str");
    expect(kindHolding(fieldKinds("int | str"), 6)).toBe("int");
    expect(kindHolding(fieldKinds("int | str"), "light blue")).toBe("str");
    expect(kindHolding(fieldKinds("int | list[int | str]"), [1, "red"])).toBe("complex");
    expect(kindHolding(fieldKinds("bool | str"), false)).toBe("bool");
  });

  it("finds nothing for an unset value", () => {
    expect(kindHolding(fieldKinds("float | None"), null)).toBeNull();
  });
});

describe("kindHolds", () => {
  it("keeps a fraction out of a whole-number box", () => {
    expect(kindHolds("int", 1.5)).toBe(false);
    expect(kindHolds("float", 1.5)).toBe(true);
  });
});
