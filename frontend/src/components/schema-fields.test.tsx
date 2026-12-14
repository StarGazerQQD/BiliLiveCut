import { useState } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import { SchemaFields, normalizeSchema } from "./schema-fields";
import { serializeFields } from "./workbench";

it("preserves nullable numbers and rejects empty or fractional integer values", () => {
  const integer = { type: "integer" };
  const field = {
    name: "n",
    type: "number" as const,
    label: "数量",
    required: true,
    step: 1,
  };
  for (const n of ["  ", null, undefined, "1.2", false, Infinity]) {
    expect(() => normalizeSchema(integer, n)).toThrow();
    expect(() => serializeFields({ n }, [field])).toThrow();
  }
  expect(
    normalizeSchema({ anyOf: [integer, { type: "null" }] }, null),
  ).toBeNull();
  expect(serializeFields({ n: "0" }, [field])).toEqual({ n: 0 });
  expect(
    serializeFields({ n: "1.2" }, [{ ...field, step: undefined }]),
  ).toEqual({ n: 1.2 });
});

it("only clears optional numbers explicitly marked as clearable", () => {
  const field = { name: "n", type: "number" as const, label: "数量" };
  const plugin = { ...field, clearOnEmpty: true };
  for (const n of ["", "  ", null]) {
    expect(serializeFields({ n }, [field])).toEqual({});
    expect(serializeFields({ n }, [plugin])).toEqual({ n: null });
  }
  expect(serializeFields({}, [plugin])).toEqual({});
});

it("keeps line breaks and fractional drafts until serialization", () => {
  const schema = {
    type: "object",
    properties: {
      names: { type: "array", items: { type: "string" } },
      scale: { type: "number" },
    },
  };
  let draft: unknown;
  function Editor() {
    const [value, setValue] = useState<unknown>({ names: ["甲"], scale: 1 });
    draft = value;
    return <SchemaFields schema={schema} value={value} onChange={setValue} />;
  }
  render(<Editor />);
  const names = screen.getByRole("textbox");
  fireEvent.change(names, { target: { value: "甲\n" } });
  expect(names).toHaveValue("甲\n");
  fireEvent.change(names, { target: { value: "甲\n乙\n" } });
  fireEvent.change(screen.getByRole("spinbutton"), {
    target: { value: "1.0" },
  });
  expect(draft).toEqual({ names: "甲\n乙\n", scale: "1.0" });
  expect(normalizeSchema(schema, draft)).toEqual({
    names: ["甲", "乙"],
    scale: 1,
  });
});

it("keeps incomplete JSON edits visible until the user completes them", () => {
  function Editor() {
    const [value, setValue] = useState<unknown>({});
    return (
      <SchemaFields
        schema={{ type: "object", additionalProperties: { type: "string" } }}
        value={value}
        onChange={setValue}
      />
    );
  }
  render(<Editor />);
  const field = screen.getByRole("textbox");
  fireEvent.change(field, { target: { value: '{"alias"' } });
  expect(field).toHaveValue('{"alias"');
  expect(() => normalizeSchema({ type: "object" }, '{"alias"')).toThrow("JSON");
  fireEvent.change(field, { target: { value: '{"alias":"名称"}' } });
  expect(field).toHaveValue('{"alias":"名称"}');
});
