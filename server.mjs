import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';

const PORT = Number(process.env.PORT || 3000);
const HOST = '0.0.0.0';
const ROOT = process.cwd();

function fileInfo(relPath) {
  const full = path.join(ROOT, relPath);
  if (!fs.existsSync(full)) return { exists: false, bytes: 0, lines: 0 };
  const stat = fs.statSync(full);
  if (stat.isDirectory()) {
    const entries = fs.readdirSync(full).filter((n) => !n.startsWith('.'));
    return { exists: true, isDir: true, count: entries.length };
  }
  const content = fs.readFileSync(full, 'utf-8');
  return {
    exists: true,
    isDir: false,
    bytes: stat.size,
    lines: content.length ? content.split('\n').length : 0,
  };
}

function getStatus() {
  return {
    workspace: 'HackerRank Orchestrate · December 2026 — Are the Campaigns Working?',
    runtime: `Node ${process.version} (preview monitor) · Python 3.11+ solution in code/`,
    artifacts: {
      'log.txt': fileInfo('log.txt'),
      'output.csv': fileInfo('output.csv'),
      'code/main.py': fileInfo('code/main.py'),
      'code/evaluation/evaluation.md': fileInfo('code/evaluation/evaluation.md'),
      'code/evaluation/usage_report.md': fileInfo('code/evaluation/usage_report.md'),
      'code/cache/media_index.json': fileInfo('code/cache/media_index.json'),
      'dataset/campaign_briefs': fileInfo('dataset/campaign_briefs'),
    },
  };
}

function escapeHtml(str) {
  return String(str)
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;');
}

function renderHtml(status) {
  const rows = Object.entries(status.artifacts)
    .map(([name, info]) => {
      const state = !info.exists
        ? 'Pending'
        : info.isDir
          ? `Ready (${info.count} items)`
          : info.bytes === 0
            ? 'Empty starter (0 B)'
            : `Present (${info.bytes.toLocaleString()} B · ${info.lines} lines)`;
      const badgeClass = !info.exists || info.bytes === 0 ? 'badge pending' : 'badge ok';
      return `<tr><td><code>${escapeHtml(name)}</code></td><td><span class="${badgeClass}">${escapeHtml(state)}</span></td></tr>`;
    })
    .join('\n');

  return `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Are the Campaigns Working? — Workspace Monitor</title>
  <style>
    body { font-family: ui-sans-serif, system-ui, -apple-system, sans-serif; margin: 0; background: #f8fafc; color: #0f172a; }
    main { max-width: 780px; margin: 48px auto; padding: 0 24px; }
    .card { background: #ffffff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 24px; box-shadow: 0 1px 2px rgba(15,23,42,0.04); }
    h1 { font-size: 20px; margin: 0 0 6px; }
    p { margin: 0 0 20px; color: #475569; font-size: 14px; line-height: 1.5; }
    table { width: 100%; border-collapse: collapse; font-size: 14px; }
    th, td { text-align: left; padding: 10px 12px; border-bottom: 1px solid #e2e8f0; }
    th { font-size: 12px; text-transform: uppercase; letter-spacing: 0.04em; color: #64748b; }
    code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 13px; }
    .badge { display: inline-block; padding: 2px 8px; border-radius: 4px; font-size: 12px; font-weight: 500; }
    .badge.ok { background: #ecfdf5; color: #065f46; }
    .badge.pending { background: #f1f5f9; color: #475569; }
  </style>
</head>
<body>
  <main>
    <div class="card">
      <h1>${escapeHtml(status.workspace)}</h1>
      <p>${escapeHtml(status.runtime)}. Read-only monitor keeping the preview server active while the Python solution is built inside <code>code/</code>.</p>
      <table>
        <thead><tr><th>Workspace Artifact</th><th>Status</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
    </div>
  </main>
</body>
</html>`;
}

const server = http.createServer((req, res) => {
  if (req.url === '/api/status') {
    const body = JSON.stringify(getStatus(), null, 2);
    res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' });
    res.end(body);
    return;
  }
  const html = renderHtml(getStatus());
  res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
  res.end(html);
});

server.listen(PORT, HOST, () => {
  console.log(`Workspace monitor listening on http://${HOST}:${PORT}`);
});
