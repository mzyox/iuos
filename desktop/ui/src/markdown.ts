const entities: Readonly<Record<string, string>> = {
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
};

export function escapeHtml(value: unknown): string {
  return String(value ?? '').replace(/[&<>"']/g, (character) => entities[character]);
}

function referenceEnd(text: string, start: number): number {
  let depth = 1;
  for (let i = start; i < text.length && text[i] !== '\n'; i++) {
    if (text[i] === '\\' && /[()\\]/.test(text[i + 1] ?? '')) i++;
    else if (text[i] === '(') depth++;
    else if (text[i] === ')' && --depth === 0) return i;
  }
  return -1;
}

function inlineMarkdown(text: string): string {
  const tokens = /`([^`]+)`|\[([^\]\n]+)\]\(|\*\*(.+?)\*\*|__(.+?)__|\*([^*\n]+)\*|\b_([^_\n]+)_\b/g;
  let output = '';
  let start = 0;
  for (let match = tokens.exec(text); match; match = tokens.exec(text)) {
    const [, code, label, strong, underscore, star, italic] = match;
    const end = label === undefined ? -1 : referenceEnd(text, tokens.lastIndex);
    if (label !== undefined && end < 0) {
      tokens.lastIndex = match.index + 1;
      continue;
    }
    output += escapeHtml(text.slice(start, match.index));
    if (code !== undefined) output += `<code>${escapeHtml(code)}</code>`;
    else if (end >= 0) {
      output += `<span class="md-ref" title="${escapeHtml(text.slice(tokens.lastIndex, end))}">${escapeHtml(label)}</span>`;
      tokens.lastIndex = end + 1;
    } else if (strong !== undefined || underscore !== undefined) output += `<strong>${inlineMarkdown(strong ?? underscore ?? '')}</strong>`;
    else output += `<em>${escapeHtml(star ?? italic)}</em>`;
    start = tokens.lastIndex;
  }
  return output + escapeHtml(text.slice(start));
}

function markdownCells(line: string): string[] {
  return line.trim().replace(/^\||\|$/g, '').split('|').map((cell) => cell.trim());
}

function markdownTable(header: string, rows: string[]): string {
  const headings = markdownCells(header).map((cell) => `<th scope="col">${inlineMarkdown(cell)}</th>`).join('');
  const body = rows.map((row) => {
    const cells = markdownCells(row).map((cell) => `<td>${inlineMarkdown(cell)}</td>`).join('');
    return `<tr>${cells}</tr>`;
  }).join('');
  return `<div class="table-scroll"><table><thead><tr>${headings}</tr></thead><tbody>${body}</tbody></table></div>`;
}

export function renderMarkdown(text: string): string {
  const lines = text.replace(/\r\n?/g, '\n').split('\n');
  const blocks: string[] = [];
  const heading = /^(#{1,6})\s+(.+)$/;
  const list = /^([-+*]|\d+\.)\s+(.+)$/;
  const fence = /^ {0,3}(\x60{3,}|~{3,})[^\n]*$/;
  const quote = /^ {0,3}>[ \t]?(.*)$/;
  const rule = /^ {0,3}(?:-{3,}|\*{3,})[ \t]*$/;
  const startsTable = (i: number) => {
    const delimiter = lines[i + 1];
    if (!lines[i].includes('|') || !delimiter) return false;
    const cells = markdownCells(delimiter);
    return cells.length === markdownCells(lines[i]).length && cells.every((cell) => /^:?-{3,}:?$/.test(cell));
  };

  for (let i = 0; i < lines.length;) {
    const line = lines[i++];
    if (!line.trim()) continue;
    const opener = line.match(fence);
    const title = line.match(heading);
    const item = line.match(list);
    const quoted = line.match(quote);
    if (opener) {
      const closing = new RegExp(`^ {0,3}${opener[1][0]}{${opener[1].length},}\\s*$`);
      const start = i;
      while (i < lines.length && !closing.test(lines[i])) i++;
      blocks.push(`<pre><code>${escapeHtml(lines.slice(start, i).join('\n'))}</code></pre>`);
      i++;
    } else if (title) {
      const level = title[1].length;
      blocks.push(`<h${level}>${inlineMarkdown(title[2])}</h${level}>`);
    } else if (rule.test(line)) {
      blocks.push('<hr>');
    } else if (quoted) {
      const entries = [quoted[1]];
      for (let next = lines[i]?.match(quote); next; next = lines[++i]?.match(quote)) entries.push(next[1]);
      blocks.push(`<blockquote><p>${entries.map(inlineMarkdown).join('<br>')}</p></blockquote>`);
    } else if (item) {
      const tag = /^\d/.test(item[1]) ? 'ol' : 'ul';
      const items = [item[2]];
      for (let next = lines[i]?.match(list); next && /^\d/.test(next[1]) === (tag === 'ol'); next = lines[++i]?.match(list)) {
        items.push(next[2]);
      }
      blocks.push(`<${tag}>${items.map((entry) => `<li>${inlineMarkdown(entry)}</li>`).join('')}</${tag}>`);
    } else if (startsTable(i - 1)) {
      const start = ++i;
      while (i < lines.length && lines[i].includes('|') && !fence.test(lines[i]) && !quote.test(lines[i])) i++;
      blocks.push(markdownTable(line, lines.slice(start, i)));
    } else {
      const paragraph = [line];
      while (i < lines.length && lines[i].trim() && !heading.test(lines[i]) && !list.test(lines[i]) &&
        !fence.test(lines[i]) && !quote.test(lines[i]) && !rule.test(lines[i]) && !startsTable(i)) paragraph.push(lines[i++]);
      blocks.push(`<p>${paragraph.map(inlineMarkdown).join('<br>')}</p>`);
    }
  }
  return blocks.join('');
}
