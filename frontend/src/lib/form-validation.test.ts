import { describe, expect, it } from "vitest";
import {
  parseBoundedNumber,
  parseOptionalBoundedNumber,
  parsePositiveIntegerList,
  validateSignedOffset,
} from "./form-validation";

describe("form-validation", () => {
  it("校验有界数字与整数约束", () => {
    expect(
      parseBoundedNumber(" 16 ", {
        label: "线程数",
        integer: true,
        min: 0,
        max: 64,
      }),
    ).toBe(16);
    expect(() => parseBoundedNumber("", { label: "线程数", min: 0 })).toThrow(
      "有效数字",
    );
    expect(() =>
      parseBoundedNumber("3.5", { label: "线程数", integer: true }),
    ).toThrow("整数");
    expect(() => parseBoundedNumber(-1, { label: "线程数", min: 0 })).toThrow(
      "不能小于 0",
    );
    expect(() => parseBoundedNumber(99, { label: "线程数", max: 64 })).toThrow(
      "不能大于 64",
    );
  });

  it("支持可选有界数字留空", () => {
    expect(parseOptionalBoundedNumber("  ", { label: "超时" })).toBeNull();
    expect(parseOptionalBoundedNumber(null, { label: "超时" })).toBeNull();
    expect(
      parseOptionalBoundedNumber("12.5", { label: "超时", min: 0, max: 30 }),
    ).toBe(12.5);
  });

  it("校验有符号时间偏移量与正整数编号列表", () => {
    expect(validateSignedOffset("-2.5", 10)).toEqual({
      valid: true,
      value: -2.5,
    });
    expect(validateSignedOffset("12", 10).valid).toBe(false);
    expect(validateSignedOffset("   ", 10).valid).toBe(false);

    expect(
      parsePositiveIntegerList("101\n 202 \n\n303", {
        label: "切片编号",
        maxItems: 5,
      }),
    ).toEqual([101, 202, 303]);
    expect(() =>
      parsePositiveIntegerList(["1", "0"], { label: "切片编号" }),
    ).toThrow("正整数切片编号");
    expect(() =>
      parsePositiveIntegerList(["1", "2", "3"], {
        label: "切片编号",
        maxItems: 2,
      }),
    ).toThrow("最多 2 个");
  });
});
