// Strict type behavior verified in sql/sql_tests.blood and summarized in
// docs/SQL_CONFORMANCE.md. Keep the SQLite3 column factual and caveats honest:
// SQLite has JSON/date functions too, just not strict storage validation.
export interface TypeComparisonRow {
  name: string;
  tag: string;
  syntax: string;
  sqlite: string;
  sqlplus: string;
}

export const typeRows: TypeComparisonRow[] = [
  {
    name: 'BOOLEAN',
    tag: 'strict 0 / 1',
    syntax: 'TRUE / FALSE literals · DEFAULT FALSE',
    sqlite:
      "No boolean storage class: TRUE / FALSE are integer 1 / 0, and the BOOLEAN declaration is only an affinity hint. 2 or 'true' can still be stored.",
    sqlplus:
      "Strict 0 / 1 on every write with TRUE / FALSE literals. Rejects 2, 'true' and NULL where NOT NULL; DEFAULT FALSE is enforced and survives dump / restore.",
  },
  {
    name: 'UUID',
    tag: '16-byte canonical',
    syntax: 'uuidv4() · uuidv7() · DEFAULT (uuidv7())',
    sqlite:
      'No native UUID type or generator functions. Stored as TEXT or BLOB exactly as supplied — no validation, normalization or canonical form.',
    sqlplus:
      'Validates text or 16-byte BLOB input and stores a 16-byte canonical BLOB projected as lowercase canonical text. Text-literal equality works; malformed UUIDs are rejected.',
  },
  {
    name: 'DATE / TIME / TIMESTAMP',
    tag: 'calendar checked',
    syntax: 'fixed-width UTC text · current_timestamp',
    sqlite:
      "No temporal storage class. You store ISO text, Julian day or epoch yourself; writes are not calendar-checked. Date functions exist, but nothing validates the column on INSERT.",
    sqlplus:
      'Fixed-width canonical UTC text: YYYY-MM-DD, HH:MM:SS.sss and YYYY-MM-DDTHH:MM:SS.sssZ. Validates leap / month / time / offset values, normalizes offsets to UTC, and lexical order equals chronological order.',
  },
  {
    name: 'JSON',
    tag: 'validated on write',
    syntax: 'json_valid · json_extract · json_type · json_array_length',
    sqlite:
      'Stored as TEXT by default (SQLite 3.45+ also offers binary JSONB). JSON functions exist, but invalid JSON is accepted on INSERT unless you add CHECK(json_valid(col)).',
    sqlplus:
      'Strict RFC 8259 validation on every write — malformed JSON, trailing text, bad escapes and non-string scalar input are rejected at the column boundary. Core JSON query helpers are built in.',
  },
  {
    name: 'DECIMAL(p, s)',
    tag: 'exact fixed point',
    syntax: 'p ≤ 19 · exact scaled i64',
    sqlite:
      'No exact decimal type. NUMERIC affinity falls back to INTEGER / REAL; fractions are binary floating point, so money-style sums are not exact by contract.',
    sqlplus:
      'Exact scaled-integer storage with strict scale, precision and overflow errors, and REAL input rejected on write. Exact SUM / MIN / MAX and ordered indexes; p ≤ 19.',
  },
];
