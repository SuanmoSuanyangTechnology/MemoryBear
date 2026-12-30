import type { WorkSheet } from 'xlsx';

export interface ImportRecord {
  line: number;
  cells: unknown[];
}

/** Parse CSV with comma/tab delimiters, escaped quotes and original line numbers. */
export function csvRecords(input: string, limits?: { rows: number; columns: number }): ImportRecord[] {
  const text = input.replace(/^\uFEFF/, '');
  let delimiter = ',';
  let inQuote = false;
  for (let i = 0; i < text.length; i++) {
    const char = text[i];
    if (char === '"') {
      if (inQuote && text[i + 1] === '"') i++;
      else inQuote = !inQuote;
    }
    if (!inQuote && (char === ',' || char === '\t')) {
      delimiter = char;
      break;
    }
    if (!inQuote && (char === '\n' || char === '\r') && text.slice(0, i).trim()) break;
  }

  const records: ImportRecord[] = [];
  let cells: unknown[] = [];
  let field = '';
  let mode: 'start' | 'plain' | 'quoted' | 'closed' = 'start';
  let line = 1;
  let startLine = 1;
  let startOffset = 0;

  const finish = (end: number) => {
    cells.push(field);
    if (text.slice(startOffset, end).trim()) records.push({ line: startLine, cells });
    if (limits && records.length > limits.rows) throw new Error('Too many rows');
    cells = [];
    field = '';
    mode = 'start';
  };

  for (let i = 0; i < text.length; i++) {
    const char = text[i];
    const newline = char === '\n' || char === '\r';
    if (mode === 'quoted') {
      if (char === '"') {
        if (text[i + 1] === '"') {
          field += '"';
          i++;
        } else mode = 'closed';
      } else if (newline) {
        field += '\n';
        if (char === '\r' && text[i + 1] === '\n') i++;
        line++;
      } else field += char;
      continue;
    }
    if (newline) {
      finish(i);
      if (char === '\r' && text[i + 1] === '\n') i++;
      line++;
      startLine = line;
      startOffset = i + 1;
    } else if (char === delimiter) {
      if (limits && cells.length >= limits.columns - 1) throw new Error('Too many columns');
      cells.push(field);
      field = '';
      mode = 'start';
    } else if (char === '"' && mode === 'start') {
      mode = 'quoted';
    } else {
      if (limits && mode === 'closed' && char.trim()) throw new Error('Invalid CSV field');
      field += char;
      mode = 'plain';
    }
  }
  if (limits && mode === 'quoted') throw new Error('Unclosed CSV field');
  finish(text.length);
  return records;
}

// 保留空白行占用的行号，让错误提示对应到原工作表。
export function sheetRecords(sheet: WorkSheet, utils: typeof import('xlsx').utils): ImportRecord[] {
  const data = utils.sheet_to_json<unknown[]>(sheet, {
    header: 1,
    defval: '',
    raw: false,
    blankrows: true,
    range: 0,
  });
  return data
    .map<ImportRecord>((cells, index) => ({ line: index + 1, cells }))
    .filter((record) => record.cells.some((value) => String(value ?? '').trim()));
}
