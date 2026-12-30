/**
 * Local parsing and sample-file generation for FAQ batch import.
 * Front-end validation only checks required fields; all business validation
 * (length, types, etc.) is left to the backend.
 */
import * as XLSX from 'xlsx';

import i18n from '@/i18n';
import type { FaqImportItem } from './types';
import { csvRecords, sheetRecords, type ImportRecord as FaqImportRawRecord } from '../../importRecords';

export type FaqImportIssueCode =
  | 'unsupportedFormat'
  | 'noSheet'
  | 'emptySheet'
  | 'encodingError'
  | 'readFailed'
  | 'emptyBatch'
  | 'badHeader'
  | 'invalidJson'
  | 'jsonNotArray'
  | 'questionRequired'
  | 'answerRequired';

export interface FaqImportIssue {
  code: FaqImportIssueCode;
  params?: Record<string, string | number>;
}

export interface FaqImportRow {
  source_position: number;
  standard_question: string;
  standard_answer: string;
  errors: FaqImportIssue[];
}

export interface FaqImportParseResult {
  rows: FaqImportRow[];
  error: FaqImportIssue | null;
  isJson: boolean;
}

export type FaqImportTemplateFormat = 'csv' | 'xlsx' | 'json';

const SUPPORTED_FILE_NAME = /\.(csv|xlsx|json)$/i;
const QUESTION_HEADERS = ['问题', 'question', 'q'];
const ANSWER_HEADERS = ['答案', 'answer', 'a'];

const issue = (code: FaqImportIssueCode, params?: Record<string, string | number>): FaqImportIssue => ({ code, params });

const toText = (value: unknown): string => (value == null ? '' : String(value).trim());

export const fileImportError = (code: FaqImportIssueCode, params?: Record<string, string | number>): FaqImportParseResult => ({
  rows: [],
  error: issue(code, params),
  isJson: false,
});

/** Only the question and answer are required; other rows pass through. */
function validate(records: FaqImportRawRecord[], isJson: boolean): FaqImportParseResult {
  const rows = records.map<FaqImportRow>((record) => {
    const standard_question = toText(record.cells[0]);
    const standard_answer = toText(record.cells[1]);
    const errors: FaqImportIssue[] = [];
    if (!standard_question) errors.push(issue('questionRequired'));
    if (!standard_answer) errors.push(issue('answerRequired'));
    return { source_position: record.line, standard_question, standard_answer, errors };
  });
  return {
    rows,
    error: rows.length ? null : issue('emptyBatch'),
    isJson,
  };
}

/**
 * Recognize and skip the "question,answer" header; treat the rest as data.
 * Header matching is case-insensitive and tolerates trailing empty columns
 * (e.g. `Question, Answer,`), as long as the first two cells are the expected
 * question/answer headers.
 */
function fromRecords(records: FaqImportRawRecord[]): FaqImportParseResult {
  const first = records[0];
  const firstCell = toText(first?.cells[0]).toLowerCase();
  if (first && QUESTION_HEADERS.includes(firstCell)) {
    const secondCell = toText(first.cells[1]).toLowerCase();
    if (!secondCell || !ANSWER_HEADERS.includes(secondCell)) {
      return fileImportError('badHeader', { line: first.line });
    }
    return validate(records.slice(1), false);
  }
  return validate(records, false);
}

/** Parse a top-level JSON array; non-object items fail the required-field check. */
function parseJsonText(input: string): FaqImportParseResult {
  let items: unknown;
  try {
    items = JSON.parse(input.replace(/^\uFEFF/, ''));
  } catch {
    return fileImportError('invalidJson');
  }
  if (!Array.isArray(items)) return fileImportError('jsonNotArray');

  const records = items.map<FaqImportRawRecord>((item, index) => {
    if (!item || typeof item !== 'object' || Array.isArray(item)) {
      return { line: index + 1, cells: [] };
    }
    const data = item as Record<string, unknown>;
    return {
      line: index + 1,
      cells: [data.question ?? data['问题'] ?? data.q, data.answer ?? data['答案'] ?? data.a],
    };
  });
  return validate(records, true);
}

/** Read only the first XLSX worksheet; blank rows keep their original line number. */
function parseWorkbook(buffer: ArrayBuffer): FaqImportParseResult {
  const workbook = XLSX.read(buffer, { type: 'array' });
  const sheet = workbook.Sheets[workbook.SheetNames[0]];
  if (!sheet) return fileImportError('noSheet');
  if (!sheet['!ref']) return fileImportError('emptySheet');
  return fromRecords(sheetRecords(sheet, XLSX.utils));
}

/** Parse a single file in the browser and map read failures to whole-file errors. */
export async function parseFaqImportFile(file: File): Promise<FaqImportParseResult> {
  try {
    const name = file.name;
    if (!SUPPORTED_FILE_NAME.test(name)) return fileImportError('unsupportedFormat');
    if (/\.xlsx$/i.test(name)) {
      const buffer = await file.arrayBuffer();
      return parseWorkbook(buffer);
    }
    const text = await file.text();
    if (text.includes('\uFFFD') || text.includes('\0')) return fileImportError('encodingError');
    return /\.json$/i.test(name) ? parseJsonText(text) : fromRecords(csvRecords(text));
  } catch {
    return fileImportError('readFailed');
  }
}

export const getFaqImportFailures = (result: FaqImportParseResult): FaqImportRow[] =>
  result.rows.filter((row) => row.errors.length > 0);

export const isFaqImportReady = (result: FaqImportParseResult | null): boolean =>
  Boolean(result && result.rows.length > 0 && !result.error && getFaqImportFailures(result).length === 0);

export const toFaqImportItems = (result: FaqImportParseResult): FaqImportItem[] =>
  result.rows.map(({ standard_question, standard_answer, source_position }) => ({
    standard_question,
    standard_answer,
    source_position,
  }));

interface FaqImportTemplateFile {
  name: string;
  mime: string;
  content: BlobPart;
}

/** Build sample files in all three supported formats. */
export function buildFaqImportTemplate(format: FaqImportTemplateFormat): FaqImportTemplateFile {
  const key = (name: string) => i18n.t(`knowledgeBase.faq.importBatch.${name}`);
  const headers = [key('templateHeaderQuestion'), key('templateHeaderAnswer')];
  const examples = [
    [key('templateQuestion1'), key('templateAnswer1')],
    [key('templateQuestion2'), key('templateAnswer2')],
  ];
  const rows = [headers, ...examples];
  const name = `${key('templateFileName')}.${format}`;
  if (format === 'csv') {
    const content = '\uFEFF' + rows.map((row) => row.map((value) => `"${value.replace(/"/g, '""')}"`).join(',')).join('\r\n');
    return { name, mime: 'text/csv;charset=utf-8', content };
  }
  if (format === 'json') {
    const content = JSON.stringify(examples.map(([question, answer]) => ({ question, answer })), null, 2);
    return { name, mime: 'application/json;charset=utf-8', content };
  }
  const workbook = XLSX.utils.book_new();
  XLSX.utils.book_append_sheet(workbook, XLSX.utils.aoa_to_sheet(rows), 'FAQ');
  return {
    name,
    mime: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    content: XLSX.write(workbook, { bookType: 'xlsx', type: 'array' }),
  };
}

/** Trigger the sample download and release the Blob URL promptly. */
export function downloadFaqImportTemplate(format: FaqImportTemplateFormat): void {
  const file = buildFaqImportTemplate(format);
  const url = URL.createObjectURL(new Blob([file.content], { type: file.mime }));
  const link = document.createElement('a');
  link.href = url;
  link.download = file.name;
  link.style.display = 'none';
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
