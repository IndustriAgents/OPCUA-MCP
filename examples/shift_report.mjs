/**
 * Read-only MCP shift report. From the repository root, start the mock with
 * `uv run --no-sync opcua-mock-server`, then run
 * `node examples/shift_report.mjs --minutes 5`.
 * Build the Node bridge first with `npm ci && npm run build` in packages/server-node.
 * Set OPCUA_SERVER_URL to select a different endpoint.
 */
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { pathToFileURL } from 'node:url';

const require = createRequire(new URL('../packages/server-node/package.json', import.meta.url));
const bridge = fileURLToPath(new URL('../packages/server-node/build/index.js', import.meta.url));

export function summarize(records) {
  const values = records.filter(r => r.status === 'Good' && typeof r.value === 'number' && Number.isFinite(r.value))
    .map(r => r.value);
  if (!values.length) return ['—', '—', '—', 0];
  let min = Infinity, max = -Infinity, sum = 0;
  for (const value of values) {
    min = Math.min(min, value);
    max = Math.max(max, value);
    sum += value;
  }
  return [min, max, sum / values.length].map(v => Number(v.toPrecision(3))).concat(values.length);
}

export function cell(value) {
  return String(value ?? '—').replaceAll('|', '\\|').replace(/[\r\n]/g, ' ');
}

export function parseMinutes(args) {
  if (!args.length) return 10;
  if (args.length !== 2 || args[0] !== '--minutes' || !/^\d+$/.test(args[1])) {
    throw new Error('Usage: node examples/shift_report.mjs [--minutes 1..1440]');
  }
  const minutes = Number(args[1]);
  if (!Number.isSafeInteger(minutes) || minutes < 1 || minutes > 1440) {
    throw new Error('--minutes must be between 1 and 1440');
  }
  return minutes;
}

export async function report(minutes) {
  const { Client } = require('@modelcontextprotocol/sdk/client/index.js');
  const { StdioClientTransport } = require('@modelcontextprotocol/sdk/client/stdio.js');
  const client = new Client({ name: 'shift-report', version: '1.0.0' });
  const transport = new StdioClientTransport({
    command: process.execPath, args: [bridge], env: { ...process.env, OPCUA_PROFILE: 'observe' },
  });
  const end = new Date();
  const start = new Date(end.getTime() - minutes * 60_000);
  const lines = ['# Shift report', '', `History window (UTC): ${start.toISOString()} to ${end.toISOString()}`, '',
    '| Sensor | Current | Status | Min | Max | Mean | Good samples | History |',
    '|---|---:|---|---:|---:|---:|---:|---|'];
  async function call(name, args) {
    const result = await client.callTool({ name, arguments: args });
    if (result.isError) throw new Error(`${name}: ${(result.content ?? []).filter(x => x.type === 'text').map(x => x.text).join(' ')}`);
    if (!result.structuredContent || !('result' in result.structuredContent)) throw new Error(`${name}: missing structured result`);
    return result.structuredContent;
  }
  try {
    await client.connect(transport);
    const browse = await call('browse_opcua_nodes', {
      browse_path: '/Objects/IndustrialControlSystem/Sensors', node_class: 'Variable',
    });
    const nodes = browse.result.nodes;
    if (!nodes.length) return '# Shift report\n\nNo sensors found.\n';
    const readings = await call('read_opcua_nodes', { node_ids: nodes.map(n => n.node_id) });
    const current = new Map(readings.result.map(r => [r.node_id, r]));
    for (const node of nodes) {
      const history = await call('read_opcua_history', {
        node_id: node.node_id, start_time: start.toISOString(), end_time: end.toISOString(),
      });
      const reading = current.get(node.node_id) ?? {};
      const fields = [node.browse_name ?? node.node_id, reading.value, reading.status ?? 'unknown',
        ...summarize(history.result), history.completeness?.complete === true ? 'complete' : 'partial/unknown'];
      lines.push(`| ${fields.map(cell).join(' | ')} |`);
    }
    return lines.join('\n') + '\n';
  } finally {
    await client.close();
  }
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  try {
    process.stdout.write(await report(parseMinutes(process.argv.slice(2))));
  } catch (error) {
    console.error(`Shift report failed: ${error.message}`);
    process.exitCode = 1;
  }
}
