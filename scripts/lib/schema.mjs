// Runs the schemas of this repository, so that what they say is what holds.
// It knows the keywords they use and refuses any other.
import path from "node:path";
import { fileURLToPath } from "node:url";
import { fail, readJson } from "./fsutil.mjs";

const SCHEMAS = fileURLToPath(new URL("../../schemas", import.meta.url));
const KEYWORDS = ["$schema", "title", "description", "default", "type", "const", "required", "additionalProperties", "properties", "items", "minItems", "minLength", "pattern"];
const WHOLE = "the file";

const typeOf = (value) => (value === null ? "null" : Array.isArray(value) ? "array" : typeof value);

/** Everything in `value` that `schema` does not allow, as sentences. */
export function violations(schema, value, at = WHOLE) {
  const unknown = Object.keys(schema).filter((keyword) => !KEYWORDS.includes(keyword));
  if (unknown.length) throw new Error(`Schema keyword ${unknown.join(", ")} is not implemented`);
  if ("const" in schema && value !== schema.const) return [`${at} must be ${JSON.stringify(schema.const)}`];
  const type = typeOf(value);
  const types = [schema.type ?? type].flat();
  if (!types.includes(type)) return [`${at} must be of type ${types.join(" or ")}, not ${type}`];

  const errors = [];
  if (type === "string") {
    if (value.length < (schema.minLength ?? 0)) errors.push(`${at} needs at least ${schema.minLength} character`);
    if (!new RegExp(schema.pattern ?? "", "u").test(value)) errors.push(`${at} is ${JSON.stringify(value)}, not ${schema.description ?? schema.pattern}`);
  } else if (type === "array") {
    if (value.length < (schema.minItems ?? 0)) errors.push(`${at} needs at least ${schema.minItems} entry`);
    if (schema.items) value.forEach((item, n) => errors.push(...violations(schema.items, item, `${at}[${n}]`)));
  } else if (type === "object") {
    const known = schema.properties ?? {};
    for (const key of schema.required ?? []) if (!Object.hasOwn(value, key)) errors.push(`${at} has no ${key}`);
    for (const [key, held] of Object.entries(value)) {
      if (Object.hasOwn(known, key)) errors.push(...violations(known[key], held, at === WHOLE ? key : `${at}.${key}`));
      else if (schema.additionalProperties === false) errors.push(`${at} has the unknown key ${key}`);
    }
  }
  return errors;
}

/** The JSON in `file`, named `label` in messages, when schemas/<name>.schema.json allows it. */
export function readValid(file, name, label) {
  const value = readJson(file);
  const errors = violations(readJson(path.join(SCHEMAS, `${name}.schema.json`)), value);
  if (errors.length) fail(`${label}: ${errors.join("; ")}`);
  return value;
}
