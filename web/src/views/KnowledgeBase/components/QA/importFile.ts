import type { TFunction } from 'i18next';
import type { ImportIssue, QaImportItem } from '../../qaTypes';
import { csvRecords, sheetRecords, type ImportRecord } from '../importRecords';

export interface LocalImport {
  items: QaImportItem[];
  errors: ImportIssue[];
  total: number;
  invalid: number;
}

const maxRows = 10_000;
const maxColumns = 64;
const aliases = {
  standard_question: ['问题', '标准问', 'question', 'q'],
  standard_answer: ['答案', '标准答案', 'answer', 'a'],
  similar_questions: ['相似问', 'similarquestions'],
  negative_questions: ['反例', 'negative_examples', 'negativeexamples', 'negativequestions'],
};
type Field = keyof typeof aliases;
type RawItem = Partial<Record<Field, unknown>>;
const fields = Object.keys(aliases) as Field[];

const column = (value: unknown) => {
  const name = String(value ?? '').trim().toLowerCase();
  return fields.find(key => key === name || aliases[key].includes(name));
};

function tableRows(records: ImportRecord[]) {
  const [header, ...rows] = records.filter(row =>
    row.cells.some(cell => String(cell ?? '').trim()),
  );
  const keys = header?.cells.map(column) ?? [];
  const recognized = keys.filter(Boolean);
  if (
    !keys.includes('standard_question')
    || !keys.includes('standard_answer')
    || new Set(recognized).size !== recognized.length
  ) {
    throw new Error('Invalid header');
  }
  return rows.map(({ line, cells }) => {
    const item: RawItem = {};
    keys.forEach((key, i) => {
      if (key) {
        item[key] = String(cells[i] ?? '').replace(/^'(?=[=+@'\-\t\r\n])/, '');
      }
    });
    const extra = cells.slice(keys.length).some(value => String(value ?? '').trim());
    return { line, item: extra ? null : item };
  });
}

function jsonRows(text: string) {
  const data: unknown = JSON.parse(text);
  if (!Array.isArray(data) || data.length > maxRows) throw new Error('Invalid array');
  return data.map((row, i) => {
    const line = i + 1;
    const item: RawItem = {};
    if (!row || typeof row !== 'object' || Array.isArray(row)) return { line, item: null };
    for (const [name, value] of Object.entries(row)) {
      const key = column(name);
      if (!key) continue;
      if (key in item) return { line, item: null };
      item[key] = value;
    }
    return { line, item };
  });
}

/** Read CSV/JSON/XLSX upload into normalized rows with original line numbers. */
function readRows(file: File): Promise<Array<{ line: number; item: RawItem | null }>> {
  if (!file.size || file.size > 50 * 1024 * 1024 || !/\.(csv|json|xlsx)$/i.test(file.name)) {
    return Promise.reject(new Error('Unsupported file'));
  }
  return file.arrayBuffer().then(buffer => {
    if (/\.xlsx$/i.test(file.name)) {
      if (new DataView(buffer).getUint32(0) !== 0x504b0304) throw new Error('Invalid workbook');
      return import('xlsx').then(({ read, utils }) => {
        const book = read(buffer, { type: 'array', sheets: 0, sheetRows: maxRows + 2 });
        const sheet = book.Sheets[book.SheetNames[0]];
        if (!sheet?.['!ref']) throw new Error('No data');
        const { e } = utils.decode_range(sheet['!fullref'] ?? sheet['!ref']);
        if (e.r > maxRows || e.c >= maxColumns) throw new Error('Worksheet too large');
        return tableRows(sheetRecords(sheet, utils));
      });
    }
    const text = new TextDecoder('utf-8', { fatal: true }).decode(buffer);
    if (text.includes('\0')) throw new Error('Invalid text');
    return /\.json$/i.test(file.name)
      ? jsonRows(text)
      : tableRows(csvRecords(text, { rows: maxRows + 1, columns: maxColumns }));
  });
}

function clean(value: unknown) {
  return typeof value === 'string' && !value.includes('\0') && !/[\uD800-\uDFFF]/u.test(value)
    ? value.trim()
    : '';
}

function phrases(value: unknown): string[] | null {
  if (value == null || value === '') return [];
  if (typeof value === 'string') {
    let parsed: unknown;
    // 导出时用 JSON 数组保留问法自身的 #。
    if (value.trimStart().startsWith('[')) {
      try {
        parsed = JSON.parse(value);
      } catch {
        // 普通问法也可以以 [ 开头
      }
    }
    value = Array.isArray(parsed) ? parsed : value.split('#');
  }
  if (!Array.isArray(value) || value.some(v => typeof v !== 'string' || (v.trim() && !clean(v)))) {
    return null;
  }
  return [...new Set(value.map(clean).filter(Boolean))];
}

/** Validate an uploaded Q&A file locally and convert it into import items plus row issues. */
export function parseQaImportFile(file: File, t: TFunction): Promise<LocalImport> {
  return readRows(file).then(rows => {
    if (!rows.length || rows.length > maxRows) throw new Error('Invalid row count');
    const items: QaImportItem[] = [];
    const errors: ImportIssue[] = [];
    for (const { line, item } of rows) {
      const question = clean(item?.standard_question);
      const answer = clean(item?.standard_answer);
      const similar = phrases(item?.similar_questions);
      const negative = phrases(item?.negative_questions);
      if (!item || !question || !answer || !similar || !negative) {
        const message = !item || !similar || !negative
          ? t('knowledgeBase.qaLibrary.invalidRow')
          : !question
            ? t('knowledgeBase.qaLibrary.missingQuestion')
            : t('knowledgeBase.qaLibrary.missingAnswer');
        if (errors.length < 200) {
          errors.push({
            position: line,
            field: 'row',
            question: question.slice(0, 200),
            message,
          });
        }
        continue;
      }
      items.push({
        source_position: line,
        standard_question: question,
        standard_answer: answer,
        similar_questions: similar,
        negative_questions: negative,
      });
    }
    return { items, errors, total: rows.length, invalid: rows.length - items.length };
  });
}
