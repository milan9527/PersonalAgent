import assert from 'node:assert/strict';
import test from 'node:test';
import {mcpExample, parseMcpImport} from './mcp-import.js';

test('imports the example and accepts the VS Code JSON shape and Bearer header', () => {
  const example = parseMcpImport(mcpExample);
  assert.equal(example.format, 'mcpServers');
  assert.deepEqual(example.connections.map(row => row.config.url),
    ['https://mcp.context7.com/mcp', 'https://mcp.deepwiki.com/mcp']);
  const batch = parseMcpImport(JSON.stringify({servers: {
    ' My docs ': {transport: 'streamable-http', url: 'https://example.com/mcp?project=docs',
      headers: {authorization: 'Bearer example-token'}}
  }}));
  assert.deepEqual(batch.connections[0].config, {
    name: 'My docs', url: 'https://example.com/mcp?project=docs', token: 'example-token'
  });
});

test('isolates unsupported entries without disclosing their credential value', () => {
  const batch = parseMcpImport(JSON.stringify({mcpServers: {
    docs: {url: 'https://example.com/mcp'},
    DOCS: {url: 'https://example.net/mcp'},
    local: {type: 'stdio', command: 'tool'},
    insecure: {url: 'http://example.com/mcp'},
    port: {url: 'https://example.com:8443/mcp'},
    headers: {url: 'https://example.com/mcp', headers: {'X-API-Key': 'private-value'}},
    paused: {url: 'https://example.com/mcp', disabled: true}
  }}));
  assert.equal(batch.connections.filter(row => row.config).length, 1);
  const errors = batch.connections.slice(1).map(row => row.error).join('\n');
  assert.match(errors, /重复/);
  assert.match(errors, /Streamable HTTP/);
  assert.match(errors, /Bearer/);
  assert.match(errors, /停用/);
  assert.doesNotMatch(errors, /private-value/);
});

test('reports malformed JSON and invalid server maps', () => {
  assert.throws(() => parseMcpImport('{'), /JSON 格式/);
  assert.throws(() => parseMcpImport('{"mcpServers":[]}'), /JSON 对象/);
  assert.throws(() => parseMcpImport('{"mcpServers":{},"servers":{}}'), /mcpServers 或 servers/);
  assert.throws(() => parseMcpImport('{"servers":{}}'), /1 至 12/);
});
