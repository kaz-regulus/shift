import { describe, expect, it } from "vitest";

import { shiftDisplay, shiftTitle } from "./shift-display";

describe("shift display", () => {
  it("uses the symbol only for visible labels", () => {
    expect(shiftDisplay({ symbol: "⑱" })).toBe("⑱");
  });

  it("keeps code and name available for title text", () => {
    expect(
      shiftTitle({ symbol: "⑱", name: "3階遅出", code: "SHIFT_18" })
    ).toBe("SHIFT_18 3階遅出 (⑱)");
  });
});
