import { saveDownload } from '@/api/qaEntries';

const phraseSeparator = '#';
const examples = [
  {
    question: '企业版套餐如何申请开具增值税专用发票？',
    answer: '登录后进入费用中心的发票管理，完成资质认证并选择订单，提交专票申请。',
    similar_questions: ['专票怎么申请？', '企业开发票流程是什么'],
    negative_examples: ['个人会员怎么退订', '如何修改登录手机号'],
  },
  {
    question: '知识库检索接口返回 429 如何处理？',
    answer: '请降低请求频率并在客户端使用指数退避重试。',
    similar_questions: ['检索报 429 怎么办', '接口限流怎么解决'],
    negative_examples: ['接口返回 401 怎么排查'],
  },
];

/** Download a Q&A import template in CSV, XLSX or JSON format. */
export function downloadTemplate(format: string, title: string) {
  const name = `${title}.${format}`;
  if (format === 'json') {
    const blob = new Blob([JSON.stringify(examples, null, 2)], { type: 'application/json' });
    saveDownload(blob, name);
    return;
  }
  const rows = [
    ['问题', '答案', '相似问', '反例'],
    ...examples.map(item => [
      item.question,
      item.answer,
      item.similar_questions.join(phraseSeparator),
      item.negative_examples.join(phraseSeparator),
    ]),
  ];
  if (format === 'xlsx') {
    void import('xlsx').then(({ utils, write }) => {
      const book = utils.book_new();
      const sheet = utils.aoa_to_sheet(rows);
      sheet['!cols'] = [{ wch: 46 }, { wch: 82 }, { wch: 48 }, { wch: 36 }];
      utils.book_append_sheet(book, sheet, 'QA');
      const blob = new Blob([write(book, { type: 'array', bookType: 'xlsx' })], {
        type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
      });
      saveDownload(blob, name);
    });
    return;
  }
  const csv = rows
    .map(row => row.map(cell => `"${cell.replaceAll('"', '""')}"`).join(','))
    .join('\r\n');
  saveDownload(new Blob(['\uFEFF', csv], { type: 'text/csv;charset=utf-8' }), name);
}
