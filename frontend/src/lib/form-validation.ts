export interface BoundedNumberSpec {
  label: string;
  integer?: boolean;
  min?: number;
  max?: number;
}

export function parseBoundedNumber(
  raw: unknown,
  spec: BoundedNumberSpec,
): number {
  const { label, integer = false, min, max } = spec;
  if (
    (typeof raw !== "string" && typeof raw !== "number") ||
    (typeof raw === "string" && !raw.trim()) ||
    !Number.isFinite(Number(raw))
  ) {
    throw new Error(`${label}必须是有效数字`);
  }
  const parsed = Number(raw);
  if (integer && !Number.isInteger(parsed)) {
    throw new Error(`${label}必须是整数`);
  }
  if (min !== undefined && parsed < min) {
    throw new Error(`${label}不能小于 ${min}`);
  }
  if (max !== undefined && parsed > max) {
    throw new Error(`${label}不能大于 ${max}`);
  }
  return parsed;
}

export function parseOptionalBoundedNumber(
  raw: unknown,
  spec: BoundedNumberSpec,
): number | null {
  if (raw === null || raw === undefined) return null;
  if (typeof raw === "string" && !raw.trim()) return null;
  return parseBoundedNumber(raw, spec);
}

export function validateSignedOffset(
  raw: string,
  maxAbs: number,
): { valid: boolean; value: number } {
  const trimmed = raw.trim();
  if (!trimmed) return { valid: false, value: Number.NaN };
  const value = Number(trimmed);
  const valid = Number.isFinite(value) && Math.abs(value) <= maxAbs;
  return { valid, value };
}

export function parsePositiveIntegerList(
  entries: unknown,
  options: { label: string; maxItems?: number },
): number[] {
  const list = Array.isArray(entries)
    ? entries
    : String(entries ?? "")
        .split("\n")
        .map((item) => item.trim())
        .filter(Boolean);
  const ids = list.map((item) => Number(item));
  const maxItems = options.maxItems ?? 32;
  if (
    ids.length > maxItems ||
    ids.some((id) => !Number.isSafeInteger(id) || id <= 0)
  ) {
    throw new Error(`请填写最多 ${maxItems} 个正整数${options.label}`);
  }
  return ids;
}
