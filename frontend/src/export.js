import { articleTitle, sourceLinks, webUrl } from './library.js';

// 只导出对用户可见的已保存问答，排除草稿、反馈备注和请求追踪。
export function transcript(session) {
  const lines = [session.title, 'AI 生成的内容仅供参考，不构成法律意见。'];
  for (const message of session.messages) {
    if (message.pending || !['assistant', 'user'].includes(message.role)) continue;
    lines.push('', message.role === 'user' ? '我的问题' : '法律助手', message.content);
    const sources = message.sources;
    if (!sources || message.role !== 'assistant') continue;
    for (const warning of sources.warnings || []) lines.push('核验提示  ' + warning);
    for (const item of sources.cited || []) {
      const index = item.evidence_index ? '[' + item.evidence_index + '] ' : '';
      lines.push('', index + articleTitle(item),
        [item.status, item.revision_date && item.revision_date + ' 修订或通过',
          item.effective_date && item.effective_date + ' 施行', item.source,
          item.version && '版本 ' + item.version].filter(Boolean).join(' · '));
      if (item.text || item.preview) lines.push(item.text || '原文片段  ' + item.preview);
      if (webUrl(item.source_url)) lines.push(webUrl(item.source_url));
    }
    for (const item of sources.unresolved || []) lines.push('待核实  ' + articleTitle(item) + '  ' + item.reason);
    for (const link of sourceLinks(sources.links)) lines.push('参考网页  ' + link.title + '  ' + link.url);
  }
  return lines.join('\n');
}

export function downloadTranscript(session) {
  const file = new Blob(['\uFEFF', transcript(session)], { type: 'text/plain;charset=utf-8' });
  const url = URL.createObjectURL(file);
  const link = document.createElement('a');
  link.href = url;
  link.download = (session.title.replace(/[\\/:*?"<>|\u0000-\u001f\u202a-\u202e]/g, '_').slice(0, 60) || '法律问答') + '.txt';
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
